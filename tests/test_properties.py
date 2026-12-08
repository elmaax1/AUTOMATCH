import os
import re
import unittest
from io import BytesIO
from decimal import Decimal
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

import dotenv
from PIL import Image
from werkzeug.datastructures import MultiDict

with patch.object(dotenv, "load_dotenv"), patch.dict(
    os.environ,
    {
        "AUTOMATCH_ENV": "test",
        "AUTOMATCH_SECRET_KEY": "test-only-property-key",
    },
):
    import app as automatch


class FakeResult:
    def __init__(self, row=None, rows=None):
        self.row = row
        self.rows = rows

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows or []


class FakePropertyDatabase:
    def __init__(self, property_row=None, photos=None):
        self.property_row = property_row or {
            "id": 5,
            "user_id": None,
            "property_type": "Casa",
            "operation": "Venta",
            "title": "CASA CON TERRENO – ANISACATE, CÓRDOBA",
            "price": 30000000,
            "currency": "ARS",
            "province": "Córdoba",
            "locality": "Anisacate",
            "neighborhood": None,
            "address_reference": (
                "Sobre Ruta Provincial 5, aproximadamente 500 metros después "
                "del cartel de bienvenida a Anisacate, mano derecha en "
                "dirección a Anisacate."
            ),
            "land_surface": 650,
            "covered_surface": None,
            "land_dimensions": "13 x 50 metros",
            "bedrooms": 2,
            "bathrooms": 1,
            "rooms": None,
            "garage": None,
            "property_state": "Obra gris",
            "services": ["Agua", "Electricidad", "Gas", "Cloacas"],
            "service_details": (
                "Instalaciones eléctricas, de agua y de gas realizadas; "
                "instalación de desagüe cloacal realizada. El agua se "
                "encuentra a 300 metros. Aberturas de aluminio con vidrios. "
                "Rejas en puertas y ventanas. Terreno cercado con alambre "
                "romboidal. Tranquera. Luz en la puerta."
            ),
            "documents": [
                "Derechos posesorios",
                "Planos",
                "Otra documentación",
            ],
            "document_details": (
                "La venta se realiza mediante cesión de derechos posesorios. "
                "Planos y documentación de construcción disponibles."
            ),
            "description": (
                "Vivienda de 2 dormitorios, cocina, comedor y 1 baño, "
                "en obra gris, sobre un terreno de 650 m². "
                "La venta se realiza mediante cesión de derechos posesorios."
            ),
            "contact_name": None,
            "contact_phone": None,
            "contact_email": None,
            "status": "published",
            "is_seed_listing": True,
        }
        self.photos = list(photos or [])
        self.queries = []
        self.property_insert = None
        self.property_update = None
        self.property_deleted = False
        self.property_suspended = False
        self.property_favorites = set()
        self.photo_inserts = []
        self.next_photo_id = 20

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        return False

    def execute(self, query, params=()):
        normalized = " ".join(query.split())
        self.queries.append((normalized, params))

        if normalized.startswith("INSERT INTO properties"):
            if "seed_key" in normalized:
                return FakeResult()
            self.property_insert = (normalized, params)
            return FakeResult({"id": 501})

        if normalized.startswith("SELECT p.*,"):
            user_id = params[0] if params else None
            row = {
                **self.property_row,
                "is_favorite": (user_id, self.property_row["id"])
                in self.property_favorites,
            }
            return FakeResult(rows=[row])
        if normalized.startswith("SELECT id FROM properties"):
            if (
                self.property_row["id"] == params[0]
                and self.property_row["status"] == "published"
            ):
                return FakeResult({"id": params[0]})
            return FakeResult()
        if normalized.startswith("SELECT 1 FROM property_favorites"):
            return FakeResult(
                {"exists": True}
                if (params[0], params[1]) in self.property_favorites
                else None
            )
        if normalized.startswith("INSERT INTO property_favorites"):
            self.property_favorites.add((params[0], params[1]))
            return FakeResult()
        if normalized.startswith("DELETE FROM property_favorites"):
            self.property_favorites.discard((params[0], params[1]))
            return FakeResult()
        if normalized.startswith(
            "SELECT * FROM properties WHERE id = %s AND status = 'published'"
        ):
            if (
                self.property_row["id"] == params[0]
                and self.property_row["status"] == "published"
            ):
                return FakeResult(self.property_row)
            return FakeResult()
        if normalized.startswith("SELECT * FROM properties"):
            return FakeResult(self.property_row)
        if normalized.startswith(
            "SELECT id, user_id, is_seed_listing FROM properties"
        ):
            return FakeResult({
                "id": self.property_row["id"],
                "user_id": self.property_row["user_id"],
                "is_seed_listing": self.property_row.get("is_seed_listing", False),
            })
        if normalized.startswith(
            "SELECT id, filename, is_cover FROM property_photos"
        ):
            return FakeResult(rows=list(self.photos))
        if normalized.startswith("SELECT filename FROM property_photos"):
            return FakeResult(rows=list(self.photos))
        if normalized.startswith("INSERT INTO property_photos"):
            self.photo_inserts.append((normalized, params))
            self.next_photo_id += 1
            self.photos.append({
                "id": self.next_photo_id,
                "filename": params[1],
                "is_cover": params[2] if len(params) > 2 else False,
            })
            return FakeResult({"id": self.next_photo_id})
        if normalized.startswith("UPDATE properties SET status = 'suspended'"):
            self.property_suspended = True
            return FakeResult()
        if normalized.startswith("UPDATE properties SET"):
            self.property_update = (normalized, params)
            return FakeResult()
        if normalized.startswith("DELETE FROM property_photos WHERE id"):
            self.photos = [
                photo for photo in self.photos
                if photo["id"] != params[0]
            ]
            return FakeResult()
        if normalized.startswith(
            "DELETE FROM property_photos WHERE property_id"
        ):
            self.photos.clear()
            return FakeResult()
        if normalized.startswith("UPDATE property_photos SET is_cover = FALSE"):
            for photo in self.photos:
                photo["is_cover"] = False
            return FakeResult()
        if normalized.startswith("UPDATE property_photos SET is_cover = TRUE"):
            photo_id = params[0]
            for photo in self.photos:
                photo["is_cover"] = photo["id"] == photo_id
            return FakeResult()
        if normalized.startswith("SELECT (SELECT COUNT(*)"):
            return FakeResult({"count": 0})
        if normalized.startswith("DELETE FROM properties"):
            self.property_deleted = True
            self.photos.clear()
            return FakeResult()
        return FakeResult()


class PropertyListingTests(unittest.TestCase):
    def setUp(self):
        self.database = FakePropertyDatabase()
        self.user = {
            "id": 9,
            "name": "Vendedora de prueba",
            "email": "vendedora@example.test",
            "phone": "+54 9 351 123 4567",
            "role": "user",
        }
        self.client = automatch.app.test_client()
        self.patches = [
            patch.object(automatch, "get_db", return_value=self.database),
            patch.object(automatch, "current_user", return_value=None),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()

    def test_seed_property_is_public_without_invented_contact_or_title(self):
        response = self.client.get("/inmuebles")

        self.assertEqual(response.status_code, 200)
        self.assertIn("CASA CON TERRENO".encode(), response.data)
        self.assertIn(b"Anisacate", response.data)
        self.assertIn(b"30.000.000", response.data)
        self.assertIn(b"650", response.data)
        self.assertIn(b"Fotograf", response.data)
        self.assertIn(b"inmueble-ilustrativo.svg", response.data)
        self.assertIn(b"Compartir CASA CON TERRENO", response.data)
        self.assertIn(b"https://wa.me/?text=", response.data)
        self.assertIn(b"Ingres\xc3\xa1 para dar Me gusta", response.data)
        self.assertNotIn(b"Escritura", response.data)

        self.assertFalse(any(
            query.startswith(("CREATE TABLE", "CREATE INDEX", "INSERT INTO properties"))
            for query, _params in self.database.queries
        ))

        detail = self.client.get("/inmueble/5")
        self.assertEqual(detail.status_code, 200)
        for expected in (
            "CASA CON TERRENO – ANISACATE, CÓRDOBA",
            "$30.000.000",
            "Venta",
            "13 x 50 metros",
            "650 m²",
            "2 dormitorios",
            "1 baño",
            "Obra gris",
            "aproximadamente 500 metros después del cartel de bienvenida",
            "Instalaciones eléctricas, de agua y de gas realizadas",
            "El agua se encuentra a 300 metros",
            "Aberturas de aluminio con vidrios",
            "Rejas en puertas y ventanas",
            "Terreno cercado con alambre romboidal",
            "Tranquera",
            "Luz en la puerta",
            "Derechos posesorios",
            "Planos y documentación de construcción disponibles",
            "Fotografías próximamente",
        ):
            self.assertIn(expected.encode(), detail.data)
        self.assertIn(b"Derechos posesorios", detail.data)
        self.assertNotIn(b"Escritura", detail.data)
        self.assertNotIn(b"351", detail.data)

    def test_catalog_filters_are_parameterized_and_detail_shows_valid_whatsapp(self):
        response = self.client.get(
            "/inmuebles?province=C%C3%B3rdoba&locality=Anisacate"
            "&property_type=Casa&operation=Venta&minimum_price=100"
            "&maximum_price=40000000&bedrooms=2"
        )

        self.assertEqual(response.status_code, 200)
        catalog_query, params = next(
            (query, params)
            for query, params in self.database.queries
            if query.startswith("SELECT p.*,")
        )
        self.assertIn("p.locality ILIKE %s", catalog_query)
        self.assertEqual(
            tuple(params),
            (
                None,
                "Casa",
                "Venta",
                "Córdoba",
                "%Anisacate%",
                Decimal("100"),
                Decimal("40000000"),
                2,
            ),
        )

        self.database.property_row["contact_phone"] = "+54 9 351 123 4567"
        self.database.property_row["contact_name"] = "Vendedora de prueba"
        with patch.object(automatch, "current_user", return_value=None):
            detail = self.client.get("/inmueble/5")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"https://wa.me/5493511234567", detail.data)
        self.assertIn(b"cesi", detail.data.lower())

    def test_property_me_gusta_requires_login_and_toggles_with_csrf(self):
        guest_response = self.client.post(
            "/inmueble/5/me-gusta",
            data={"csrf_token": "valid-csrf-token"},
        )
        self.assertEqual(guest_response.status_code, 302)
        self.assertIn("/ingresar?next=/inmueble/5/me-gusta", guest_response.headers["Location"])

        with self.client.session_transaction() as session:
            session["user_id"] = self.user["id"]
            session["form_csrf_token"] = "valid-csrf-token"

        invalid_csrf = self.client.post(
            "/inmueble/5/me-gusta",
            data={"csrf_token": "incorrecto"},
        )
        self.assertEqual(invalid_csrf.status_code, 400)

        with patch.object(automatch, "current_user", return_value=self.user):
            added = self.client.post(
                "/inmueble/5/me-gusta",
                data={"csrf_token": "valid-csrf-token", "next": "/inmueble/5"},
            )
            self.assertEqual(added.status_code, 302)
            self.assertEqual(added.headers["Location"], "/inmueble/5")
            self.assertIn((self.user["id"], 5), self.database.property_favorites)

            detail = self.client.get("/inmueble/5")
            self.assertIn(b"Te gusta", detail.data)
            self.assertIn(b'aria-pressed="true"', detail.data)

            removed = self.client.post(
                "/inmueble/5/me-gusta",
                data={"csrf_token": "valid-csrf-token", "next": "/inmueble/5"},
            )
        self.assertEqual(removed.status_code, 302)
        self.assertNotIn((self.user["id"], 5), self.database.property_favorites)

    def test_property_catalog_has_whatsapp_share_link(self):
        response = self.client.get("/inmuebles")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'aria-label="Compartir CASA CON TERRENO', response.data)
        self.assertIn(b"https://wa.me/?text=", response.data)
        share_link = re.search(
            rb'href="(https://wa\.me/\?text=[^"]+)"',
            response.data,
        ).group(1).decode("ascii")
        message = parse_qs(urlparse(share_link).query)["text"][0]
        self.assertEqual(
            message,
            "CASA CON TERRENO – ANISACATE, CÓRDOBA - $30.000.000,00 - "
            "Anisacate, Córdoba https://localhost/compartir/inmueble/5",
        )
        self.assertNotIn("https://localhost/inmueble/5", message)

    def test_share_property_uses_cover_and_public_open_graph_urls(self):
        self.database.photos = [
            {"id": 31, "filename": "inmueble_primera.jpg", "is_cover": False},
            {"id": 32, "filename": "inmueble_portada.jpg", "is_cover": True},
        ]
        with patch.object(
            automatch,
            "get_public_photo_url",
            return_value="https://storage.example.test/inmueble_portada.jpg",
        ):
            response = self.client.get("/compartir/inmueble/5")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b'<meta property="og:url" content="https://localhost/compartir/inmueble/5">',
            response.data,
        )
        self.assertIn(
            b'<meta property="og:image" content="https://storage.example.test/inmueble_portada.jpg">',
            response.data,
        )
        self.assertIn(
            b'<meta name="twitter:image" content="https://storage.example.test/inmueble_portada.jpg">',
            response.data,
        )
        self.assertIn(
            b'<meta name="twitter:card" content="summary_large_image">',
            response.data,
        )
        self.assertIn(
            (
                '<meta property="og:title" content="{} | AUTOMATCHCBA">'
                .format(self.database.property_row["title"])
            ).encode(),
            response.data,
        )
        self.assertIn(
            b'<meta property="og:description" content="Vivienda de 2 dormitorios',
            response.data,
        )
        self.assertIn("CASA CON TERRENO".encode(), response.data)
        self.assertIn("Vivienda de 2 dormitorios".encode(), response.data)
        self.assertIn(b"src=\"https://storage.example.test/inmueble_portada.jpg\"", response.data)

    def test_share_property_uses_first_photo_when_none_is_cover(self):
        self.database.photos = [
            {"id": 31, "filename": "inmueble_primera.jpg", "is_cover": False},
            {"id": 32, "filename": "inmueble_segunda.jpg", "is_cover": False},
        ]
        with patch.object(
            automatch,
            "get_public_photo_url",
            return_value="https://storage.example.test/inmueble_primera.jpg",
        ) as public_photo_url:
            response = self.client.get("/compartir/inmueble/5")

        self.assertEqual(response.status_code, 200)
        public_photo_url.assert_called_once_with("inmueble_primera.jpg")
        self.assertIn(
            b'content="https://storage.example.test/inmueble_primera.jpg"',
            response.data,
        )

    def test_share_property_uses_institutional_image_when_no_photos(self):
        self.database.photos = []
        response = self.client.get("/compartir/inmueble/5")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b'<meta property="og:image" content="https://localhost/static/icono-automatchcba-preview.jpg">',
            response.data,
        )
        self.assertIn(
            b'<meta name="twitter:image" content="https://localhost/static/icono-automatchcba-preview.jpg">',
            response.data,
        )

    def test_share_property_is_only_available_for_published_listings(self):
        self.database.property_row["status"] = "draft"

        response = self.client.get("/compartir/inmueble/5")

        self.assertEqual(response.status_code, 404)

    def test_property_detail_whatsapp_message_uses_share_url_and_keeps_details(self):
        response = self.client.get("/inmueble/5")

        self.assertEqual(response.status_code, 200)
        share_link = re.search(
            rb'href="(https://wa\.me/\?text=[^"]+)"',
            response.data,
        ).group(1).decode("ascii")
        message = parse_qs(urlparse(share_link).query)["text"][0]
        self.assertEqual(
            message,
            "CASA CON TERRENO – ANISACATE, CÓRDOBA - $30.000.000,00 - "
            "Anisacate, Córdoba https://localhost/compartir/inmueble/5",
        )

    def test_publish_requires_login_and_registered_return_path(self):
        response = self.client.get("/publicar-inmueble")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers["Location"],
            "/registro?next=/publicar-inmueble",
        )

    def test_registration_explains_property_publication(self):
        response = self.client.get("/registro?next=%2Fpublicar-inmueble")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"publicar un inmueble", response.data)

    def test_authenticated_publish_saves_property_and_selected_cover(self):
        with self.client.session_transaction() as session:
            session["user_id"] = self.user["id"]
            session["form_csrf_token"] = "valid-csrf-token"

        jpeg_one = BytesIO()
        Image.new("RGB", (4, 4), "red").save(jpeg_one, format="JPEG")
        jpeg_two = BytesIO()
        Image.new("RGB", (4, 4), "blue").save(jpeg_two, format="JPEG")
        jpeg_one.seek(0)
        jpeg_two.seek(0)
        form_data = {
            "csrf_token": "valid-csrf-token",
            "property_type": "Casa",
            "operation": "Venta",
            "title": "Casa con patio",
            "price": "250000",
            "currency": "ARS",
            "province": "Córdoba",
            "locality": "Villa Allende",
            "address_reference": "A dos cuadras de la plaza",
            "land_surface": "180",
            "covered_surface": "90",
            "land_dimensions": "9 x 20 metros",
            "bedrooms": "2",
            "bathrooms": "1",
            "rooms": "4",
            "garage": "on",
            "property_state": "Buen estado",
            "services": ["Agua", "Gas"],
            "service_details": "Servicios conectados.",
            "documents": ["Planos"],
            "document_details": "Planos disponibles.",
            "description": "Casa de prueba con patio y servicios conectados.",
            "contact_name": "Vendedora de prueba",
            "contact_phone": "+54 9 351 123 4567",
            "contact_email": "vendedora@example.test",
            "cover_photo_index": "1",
            "photos": [
                (jpeg_one, "frente.jpg"),
                (jpeg_two, "patio.jpg"),
            ],
        }

        with patch.object(automatch, "current_user", return_value=self.user):
            form_page = self.client.get("/publicar-inmueble")
            self.assertEqual(form_page.status_code, 200)
            self.assertIn(b'name="property_type"', form_page.data)
            self.assertIn(b'name="photos"', form_page.data)
            self.assertNotIn(b'name="contact_name" required', form_page.data)
            self.assertNotIn(
                f'value="{self.user["phone"]}"'.encode(),
                form_page.data,
            )
            self.assertNotIn(self.user["email"].encode(), form_page.data)

        with (
            patch.object(automatch, "current_user", return_value=self.user),
            patch.object(automatch, "upload_photo_to_storage") as upload,
        ):
            response = self.client.post(
                "/publicar-inmueble",
                data=form_data,
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            flashed_messages = session.get("_flashes", [])
        self.assertEqual(
            response.headers["Location"],
            "/inmueble/501",
            (flashed_messages, self.database.queries),
        )
        self.assertIsNotNone(self.database.property_insert)
        insert_query, insert_values = self.database.property_insert
        self.assertIn("INSERT INTO properties", insert_query)
        self.assertEqual(insert_values[0], self.user["id"])
        self.assertEqual(insert_values[1:6], (
            "Casa",
            "Venta",
            "Casa con patio",
            Decimal("250000"),
            "ARS",
        ))
        self.assertEqual(len(self.database.photo_inserts), 2)
        self.assertEqual(
            [params[2] for _query, params in self.database.photo_inserts],
            [False, True],
        )
        self.assertEqual(upload.call_count, 2)
        self.assertTrue(all(
            filename.startswith("inmueble_")
            for filename in [call.args[1] for call in upload.call_args_list]
        ))
        self.database.property_row["id"] = 501
        self.database.property_row["user_id"] = self.user["id"]
        with patch.object(automatch, "current_user", return_value=self.user):
            detail = self.client.get("/inmueble/501")
        self.assertEqual(detail.status_code, 200)
        self.assertGreaterEqual(detail.data.count(b"/uploads/inmueble_"), 2)

    def test_property_detail_renders_gallery_photos(self):
        self.database.photos = [
            {"id": 31, "filename": "inmueble_portada.jpg", "is_cover": True},
            {"id": 32, "filename": "inmueble_lateral.jpg", "is_cover": False},
        ]
        response = self.client.get("/inmueble/5")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"/uploads/inmueble_portada.jpg", response.data)
        self.assertIn(b"/uploads/inmueble_lateral.jpg", response.data)

    def test_owner_can_edit_and_replace_the_cover_photo(self):
        self.database.property_row["user_id"] = self.user["id"]
        self.database.photos = [
            {"id": 10, "filename": "inmueble_anterior.jpg", "is_cover": True},
            {"id": 11, "filename": "inmueble_secundaria.jpg", "is_cover": False},
        ]
        with self.client.session_transaction() as session:
            session["user_id"] = self.user["id"]
            session["form_csrf_token"] = "valid-csrf-token"

        with patch.object(automatch, "current_user", return_value=self.user):
            form_page = self.client.get("/inmueble/5/editar")
        self.assertEqual(form_page.status_code, 200)
        self.assertIn(b"Quitar fotograf\xc3\xada", form_page.data)

        jpeg = BytesIO()
        Image.new("RGB", (4, 4), "green").save(jpeg, format="JPEG")
        jpeg.seek(0)
        form_data = {
            "csrf_token": "valid-csrf-token",
            "property_type": "Casa",
            "operation": "Venta",
            "title": "Casa actualizada",
            "price": "300000",
            "currency": "ARS",
            "province": "Córdoba",
            "locality": "Anisacate",
            "land_surface": "650",
            "bedrooms": "2",
            "bathrooms": "1",
            "property_state": "Obra gris",
            "services": ["Agua", "Electricidad"],
            "documents": ["Derechos posesorios", "Planos"],
            "description": "Descripción actualizada de la propiedad.",
            "contact_name": "Vendedora de prueba",
            "contact_phone": "+54 9 351 123 4567",
            "cover_choice": "new:0",
            "remove_photo_ids": ["10"],
            "photos": [(jpeg, "nueva.jpg")],
        }
        with (
            patch.object(automatch, "current_user", return_value=self.user),
            patch.object(automatch, "upload_photo_to_storage") as upload,
            patch.object(automatch, "delete_photo_from_storage") as delete,
        ):
            response = self.client.post(
                "/inmueble/5/editar",
                data=form_data,
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/inmueble/5")
        self.assertIsNotNone(self.database.property_update)
        self.assertEqual(len(self.database.photo_inserts), 1)
        self.assertEqual(upload.call_count, 1)
        self.assertEqual(delete.call_args.args[0], "inmueble_anterior.jpg")
        covers = [photo for photo in self.database.photos if photo["is_cover"]]
        self.assertEqual(len(covers), 1)
        self.assertTrue(covers[0]["filename"].startswith("inmueble_"))

    def test_owner_can_delete_property_and_its_storage_photos(self):
        self.database.property_row["user_id"] = self.user["id"]
        self.database.property_row["is_seed_listing"] = False
        self.database.photos = [
            {"id": 10, "filename": "inmueble_eliminar.jpg", "is_cover": True},
        ]
        with self.client.session_transaction() as session:
            session["user_id"] = self.user["id"]
            session["form_csrf_token"] = "valid-csrf-token"

        with (
            patch.object(automatch, "current_user", return_value=self.user),
            patch.object(automatch, "delete_photo_from_storage") as delete,
        ):
            response = self.client.post(
                "/inmueble/5/eliminar",
                data={"csrf_token": "valid-csrf-token"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/inmuebles")
        self.assertTrue(self.database.property_deleted)
        delete.assert_called_once_with("inmueble_eliminar.jpg")

    def test_seed_listing_can_be_removed_without_being_recreated(self):
        self.database.property_row["user_id"] = self.user["id"]
        self.database.property_row["is_seed_listing"] = True
        with self.client.session_transaction() as session:
            session["user_id"] = self.user["id"]
            session["form_csrf_token"] = "valid-csrf-token"

        with patch.object(automatch, "current_user", return_value=self.user):
            response = self.client.post(
                "/inmueble/5/eliminar",
                data={"csrf_token": "valid-csrf-token"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.database.property_suspended)
        self.assertFalse(self.database.property_deleted)

    def test_other_user_cannot_edit_seed_listing(self):
        other_user = {**self.user, "id": 42}
        with self.client.session_transaction() as session:
            session["user_id"] = other_user["id"]
        with patch.object(automatch, "current_user", return_value=other_user):
            response = self.client.get("/inmueble/5/editar")
        self.assertEqual(response.status_code, 403)

    def test_property_form_rejects_negative_prices(self):
        values = MultiDict([
            ("property_type", "Casa"),
            ("operation", "Venta"),
            ("currency", "ARS"),
            ("province", "Córdoba"),
            ("title", "Casa de prueba"),
            ("locality", "Anisacate"),
            ("description", "Descripción suficientemente extensa."),
            ("price", "-10"),
            ("contact_name", "Vendedora"),
        ])

        with self.assertRaisesRegex(ValueError, "precio válido"):
            automatch.parse_property_form(values)

    def test_property_contact_fields_are_optional(self):
        values = MultiDict([
            ("property_type", "Casa"),
            ("operation", "Venta"),
            ("currency", "ARS"),
            ("province", "Córdoba"),
            ("title", "Casa de prueba"),
            ("locality", "Anisacate"),
            ("description", "Descripción suficientemente extensa."),
            ("price", "30000000"),
        ])

        parsed = automatch.parse_property_form(values)

        self.assertIsNone(parsed["contact_name"])
        self.assertIsNone(parsed["contact_phone"])
        self.assertIsNone(parsed["contact_email"])

    def test_32mb_limit_applies_only_to_property_upload_routes(self):
        self.assertEqual(
            automatch.app.config["MAX_CONTENT_LENGTH"],
            8 * 1024 * 1024,
        )
        for path, endpoint in (
            ("/publicar-inmueble", "property_publish"),
            ("/inmueble/5/editar", "property_edit"),
        ):
            with automatch.app.test_request_context(path, method="POST"):
                self.assertEqual(automatch.request.endpoint, endpoint)
                automatch.app.preprocess_request()
                self.assertEqual(
                    automatch.request.max_content_length,
                    32 * 1024 * 1024,
                )

        with automatch.app.test_request_context("/publicar", method="POST"):
            self.assertEqual(automatch.request.endpoint, "publish")
            automatch.app.preprocess_request()
            self.assertEqual(
                automatch.request.max_content_length,
                8 * 1024 * 1024,
            )

    def test_local_phone_without_country_code_does_not_create_whatsapp_link(self):
        self.assertIsNone(
            automatch.normalize_property_whatsapp("351 123 4567")
        )


if __name__ == "__main__":
    unittest.main()
