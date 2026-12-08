from io import BytesIO
from pathlib import Path
from datetime import timedelta
from urllib.parse import urlsplit
import os
import re
import zipfile
import boto3
import secrets
import hashlib
import hmac
from decimal import Decimal, InvalidOperation
import psycopg
from psycopg.rows import dict_row
import requests
from functools import wraps
from uuid import uuid4

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from PIL import Image, UnidentifiedImageError

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
SECRET_FILE = BASE_DIR / ".automatch_secret"

AUTOMATCH_ENV = os.getenv("AUTOMATCH_ENV", "development").strip().lower()
if AUTOMATCH_ENV not in {"development", "test", "production"}:
    raise RuntimeError(
        "AUTOMATCH_ENV debe ser development, test o production."
    )

is_production = AUTOMATCH_ENV == "production"


def get_app_secret_key(secret_file, configured_secret, environment):
    if configured_secret and configured_secret.strip():
        return configured_secret

    if environment == "production":
        raise RuntimeError(
            "AUTOMATCH_SECRET_KEY debe configurarse en producción."
        )

    if not secret_file.exists():
        secret_file.write_text(secrets.token_hex(32), encoding="utf-8")

    secret_key = secret_file.read_text(encoding="utf-8").strip()
    if not secret_key:
        raise RuntimeError("El archivo de clave secreta está vacío.")
    return secret_key


def secure_session_cookie(environment, https_override):
    return environment == "production" or https_override.strip() == "1"


app = Flask(__name__)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=secure_session_cookie(
        AUTOMATCH_ENV, os.getenv("AUTOMATCH_HTTPS", "0")
    ),
)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
MAX_CONTENT_LENGTH = 8 * 1024 * 1024
MAX_PROPERTY_CONTENT_LENGTH = 32 * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
app.config["UPLOAD_FOLDER"] = str(UPLOAD_DIR)

# La clave se conserva entre reinicios. No compartas el archivo .automatch_secret.
app.secret_key = get_app_secret_key(
    SECRET_FILE,
    os.environ.get("AUTOMATCH_SECRET_KEY"),
    AUTOMATCH_ENV
)


@app.before_request
def set_property_upload_limit():
    if (
        request.method == "POST"
        and request.endpoint in {"property_publish", "property_edit"}
    ):
        request.max_content_length = MAX_PROPERTY_CONTENT_LENGTH


@app.template_filter("precio_es")
def precio_es(value):
    return "{:,.2f}".format(value).translate(str.maketrans({",": ".", ".": ","}))


ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

PROVINCES = [
    "Buenos Aires",
    "Catamarca",
    "Chaco",
    "Chubut",
    "Ciudad Autonoma de Buenos Aires (CABA)",
    "Cordoba",
    "Corrientes",
    "Entre Rios",
    "Formosa",
    "Jujuy",
    "La Pampa",
    "La Rioja",
    "Mendoza",
    "Misiones",
    "Neuquen",
    "Rio Negro",
    "Salta",
    "San Juan",
    "San Luis",
    "Santa Cruz",
    "Santa Fe",
    "Santiago del Estero",
    "Tierra del Fuego, Antartida e Islas del Atlantico Sur",
    "Tucuman",
]

PROPERTY_TYPES = (
    "Casa",
    "Departamento",
    "Terreno",
    "Cabaña",
    "Quinta",
    "Campo",
    "Local comercial",
    "Otro",
)
PROPERTY_OPERATIONS = ("Venta", "Alquiler")
PROPERTY_PROVINCES = [
    "Córdoba" if province == "Cordoba" else province
    for province in PROVINCES
]
PROPERTY_SERVICES = ("Agua", "Electricidad", "Gas", "Cloacas")
PROPERTY_DOCUMENTS = (
    "Escritura",
    "Boleto de compraventa",
    "Derechos posesorios",
    "Planos",
    "Otra documentación",
)
MAX_PROPERTY_PHOTOS = 12
PROPERTY_STATES = (
    "A estrenar",
    "Muy buen estado",
    "Buen estado",
    "A refaccionar",
    "Obra gris",
    "En construcción",
    "Otro",
)



def get_s3_client():
    variables = [
        "SUPABASE_S3_ENDPOINT_URL",
        "SUPABASE_S3_REGION",
        "SUPABASE_S3_ACCESS_KEY_ID",
        "SUPABASE_S3_SECRET_ACCESS_KEY",
        "SUPABASE_STORAGE_BUCKET",
    ]

    faltantes = [nombre for nombre in variables if not os.environ.get(nombre)]
    if faltantes:
        raise RuntimeError(
            "Faltan variables de configuraciÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³n de Supabase Storage: "
            + ", ".join(faltantes)
        )

    return boto3.client(
        "s3",
        endpoint_url=os.environ["SUPABASE_S3_ENDPOINT_URL"],
        region_name=os.environ["SUPABASE_S3_REGION"],
        aws_access_key_id=os.environ["SUPABASE_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["SUPABASE_S3_SECRET_ACCESS_KEY"],
    )



def upload_photo_to_storage(photo, filename, tipo_mime):
    bucket = os.environ["SUPABASE_STORAGE_BUCKET"]
    photo.stream.seek(0)

    get_s3_client().upload_fileobj(
        photo.stream,
        bucket,
        filename,
        ExtraArgs={
            "ContentType": tipo_mime
        },
    )


def delete_photo_from_storage(filename):
    bucket = os.environ["SUPABASE_STORAGE_BUCKET"]

    get_s3_client().delete_object(
        Bucket=bucket,
        Key=filename
    )



def get_public_photo_url(filename):
    from urllib.parse import quote

    base = os.environ["SUPABASE_URL"].rstrip("/")
    bucket = os.environ["SUPABASE_STORAGE_BUCKET"]
    nombre = quote(filename, safe="")

    return f"{base}/storage/v1/object/public/{bucket}/{nombre}"


def get_db():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("No se encontrÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³ DATABASE_URL en la configuraciÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³n.")
    return psycopg.connect(url, row_factory=dict_row)


def normalize_property_phone(value):
    value = (value or "").strip()
    if not value or not re.fullmatch(r"\+?[\d\s().-]{8,40}", value):
        return None
    digits = re.sub(r"\D", "", value)
    return digits if 8 <= len(digits) <= 15 and digits[0] != "0" else None


def normalize_property_whatsapp(value):
    digits = normalize_property_phone(value)
    if not digits:
        return None
    value = value.strip()
    has_country_code = value.startswith("+") or digits.startswith("54")
    return digits if has_country_code else None


def parse_property_form(form):
    property_type = form.get("property_type", "").strip()
    operation = form.get("operation", "").strip()
    currency = form.get("currency", "").strip()
    province = form.get("province", "").strip()
    title = form.get("title", "").strip()
    locality = form.get("locality", "").strip()
    description = form.get("description", "").strip()

    if property_type not in PROPERTY_TYPES:
        raise ValueError("Seleccioná un tipo de propiedad válido.")
    if operation not in PROPERTY_OPERATIONS:
        raise ValueError("Seleccioná una operación válida.")
    if currency not in {"ARS", "USD"}:
        raise ValueError("Seleccioná una moneda válida.")
    if province not in PROPERTY_PROVINCES:
        raise ValueError("Seleccioná una provincia válida.")
    if not title or len(title) > 180:
        raise ValueError("El título es obligatorio y no puede superar 180 caracteres.")
    if not locality or len(locality) > 120:
        raise ValueError("La localidad es obligatoria y no puede superar 120 caracteres.")
    if len(description) < 20 or len(description) > 20000:
        raise ValueError("La descripción debe tener entre 20 y 20.000 caracteres.")

    try:
        price = Decimal(form.get("price", "").strip().replace(",", "."))
        if (
            not price.is_finite()
            or price <= 0
            or price > Decimal("999999999999.99")
        ):
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        raise ValueError("Ingresá un precio válido mayor que cero.")

    def optional_surface(field, label):
        value = form.get(field, "").strip()
        if not value:
            return None
        try:
            surface = Decimal(value.replace(",", "."))
            if (
                not surface.is_finite()
                or surface <= 0
                or surface > Decimal("999999999.99")
            ):
                raise InvalidOperation
            return surface
        except (InvalidOperation, ValueError):
            raise ValueError(f"La {label} debe ser un número mayor que cero.")

    def optional_count(field, label):
        value = form.get(field, "").strip()
        if not value:
            return None
        try:
            count = int(value)
        except ValueError:
            raise ValueError(f"La cantidad de {label} debe ser un número entero.")
        if not 0 <= count <= 99:
            raise ValueError(f"La cantidad de {label} debe estar entre 0 y 99.")
        return count

    services = form.getlist("services")
    if any(service not in PROPERTY_SERVICES for service in services):
        raise ValueError("Seleccioná servicios válidos.")
    documents = form.getlist("documents")
    if any(document not in PROPERTY_DOCUMENTS for document in documents):
        raise ValueError("Seleccioná documentación válida.")
    property_state = form.get("property_state", "").strip()
    if property_state and property_state not in PROPERTY_STATES:
        raise ValueError("Seleccioná un estado de propiedad válido.")

    address_reference = form.get("address_reference", "").strip()
    neighborhood = form.get("neighborhood", "").strip()
    land_dimensions = form.get("land_dimensions", "").strip()
    service_details = form.get("service_details", "").strip()
    document_details = form.get("document_details", "").strip()
    contact_name = form.get("contact_name", "").strip()
    contact_phone = form.get("contact_phone", "").strip()
    contact_email = form.get("contact_email", "").strip().lower()

    for value, maximum, label in (
        (address_reference, 300, "La referencia de ubicación"),
        (neighborhood, 120, "El barrio"),
        (land_dimensions, 120, "Las medidas del terreno"),
        (service_details, 3000, "Los detalles de servicios"),
        (document_details, 3000, "Los detalles de documentación"),
        (contact_name, 120, "El nombre de contacto"),
        (contact_phone, 40, "El teléfono"),
        (contact_email, 180, "El correo electrónico"),
    ):
        if len(value) > maximum:
            raise ValueError(f"{label} supera el máximo de {maximum} caracteres.")
    if contact_phone and not normalize_property_phone(contact_phone):
        raise ValueError("El teléfono debe tener entre 8 y 15 dígitos.")
    if contact_email and not re.fullmatch(
        r"[^@\s]+@[^@\s]+\.[^@\s]+", contact_email
    ):
        raise ValueError("Ingresá un correo electrónico válido.")

    return {
        "property_type": property_type,
        "operation": operation,
        "title": title,
        "price": price,
        "currency": currency,
        "province": province,
        "locality": locality,
        "neighborhood": neighborhood or None,
        "address_reference": address_reference or None,
        "land_surface": optional_surface("land_surface", "superficie del terreno"),
        "covered_surface": optional_surface("covered_surface", "superficie cubierta"),
        "land_dimensions": land_dimensions or None,
        "bedrooms": optional_count("bedrooms", "dormitorios"),
        "bathrooms": optional_count("bathrooms", "baños"),
        "rooms": optional_count("rooms", "ambientes"),
        "garage": form.get("garage") == "on",
        "property_state": property_state or None,
        "services": list(dict.fromkeys(services)),
        "service_details": service_details or None,
        "documents": list(dict.fromkeys(documents)),
        "document_details": document_details or None,
        "description": description,
        "contact_name": contact_name or None,
        "contact_phone": contact_phone or None,
        "contact_email": contact_email or None,
    }


def collect_property_photos(files):
    photos = []
    for photo in files:
        if not photo or not photo.filename:
            continue
        original_name = photo.filename.replace("\\", "/").split("/")[-1]
        mime_type = validar_fotografia(photo, original_name)
        if not mime_type:
            raise ValueError(
                "Una fotografía no es válida. Usá imágenes JPG, PNG o WEBP auténticas."
            )
        photos.append((photo, original_name, mime_type))
        if len(photos) > MAX_PROPERTY_PHOTOS:
            raise ValueError(
                f"Podés cargar hasta {MAX_PROPERTY_PHOTOS} fotografías por inmueble."
            )
    return photos


def property_insert_values(values, user_id):
    return (
        user_id,
        values["property_type"],
        values["operation"],
        values["title"],
        values["price"],
        values["currency"],
        values["province"],
        values["locality"],
        values["neighborhood"],
        values["address_reference"],
        values["land_surface"],
        values["covered_surface"],
        values["land_dimensions"],
        values["bedrooms"],
        values["bathrooms"],
        values["rooms"],
        values["garage"],
        values["property_state"],
        values["services"],
        values["service_details"],
        values["documents"],
        values["document_details"],
        values["description"],
        values["contact_name"],
        values["contact_phone"],
        values["contact_email"],
    )


def ensure_vehicles_plate_column(db):
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS plate VARCHAR(8)")
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS owner_payout NUMERIC(14,2)")
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS owner_name VARCHAR(160)")
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS owner_phone VARCHAR(40)")
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS owner_dni VARCHAR(30)")
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS estimator_table_value NUMERIC(14,2)")
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS estimator_transfer_cost NUMERIC(14,2)")
    db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS estimator_year_origin VARCHAR(80)")
    db.execute("CREATE INDEX IF NOT EXISTS vehicles_plate_idx ON vehicles (plate)")


def normalize_vehicle_plate(value):
    plate = "".join(
        char for char in (value or "").upper()
        if char.isascii() and char.isalnum()
    )
    return plate if 5 <= len(plate) <= 8 else None



def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    with get_db() as db:
        return db.execute(
            "SELECT id, name, email, role FROM users WHERE id = %s", (user_id,)
        ).fetchone()


@app.context_processor
def inject_user():
    return {
        "usuario_actual": current_user(),
        "csrf_token": get_form_csrf_token()
    }


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("user_id"):
            flash("Para continuar, primero tenÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â©s que ingresar a tu cuenta.", "error")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped_view


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def validar_fotografia(photo, filename):
    if not filename or not allowed_file(filename):
        return None

    formatos = {
        "jpg": ("JPEG", "image/jpeg"),
        "jpeg": ("JPEG", "image/jpeg"),
        "png": ("PNG", "image/png"),
        "webp": ("WEBP", "image/webp"),
    }

    extension = filename.rsplit(".", 1)[1].lower()
    formato_esperado, tipo_mime = formatos[extension]

    try:
        import warnings

        photo.stream.seek(0)

        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            with Image.open(photo.stream) as imagen:
                if imagen.format != formato_esperado:
                    return None
                imagen.verify()

        return tipo_mime

    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        return None

    finally:
        photo.stream.seek(0)



_visit_table_ready = False

def registrar_visita():
    global _visit_table_ready

    with get_db() as db:
        if not _visit_table_ready:
            db.execute("""
                CREATE TABLE IF NOT EXISTS site_visits (
                    id BIGSERIAL PRIMARY KEY,
                    visited_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            _visit_table_ready = True

        user_id = session.get("user_id")
        if user_id:
            user = db.execute(
                "SELECT role FROM users WHERE id = %s",
                (user_id,)
            ).fetchone()
            if user and user["role"] == "admin":
                return

        db.execute("INSERT INTO site_visits DEFAULT VALUES")




@app.route("/")
def index():
    registrar_visita()
    query = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    max_price = request.args.get("max_price", "").strip()
    province = request.args.get("province", "").strip()
    if province not in PROVINCES:
        province = ""

    if session.get("user_id"):
        sql = """
            SELECT v.*,
            CASE WHEN v.featured = 1 AND v.featured_until IS NOT NULL
                 AND v.featured_until > CURRENT_TIMESTAMP
                 THEN 1 ELSE 0 END AS is_featured_active,
            (SELECT filename FROM vehicle_photos p
             WHERE p.vehicle_id = v.id ORDER BY p.is_cover DESC, p.id LIMIT 1) AS photo,
            EXISTS (
                SELECT 1 FROM favorites f
                WHERE f.vehicle_id = v.id
                  AND f.user_id = %s
            ) AS is_favorite
            FROM vehicles v
            WHERE v.status = 'published'
        """
        params = [session.get("user_id")]
        if province:
            sql += " AND v.province = %s"
            params.append(province)
        if query:
            sql += " AND (v.brand ILIKE %s OR v.model ILIKE %s OR v.location ILIKE %s)"
            term = f"%{query}%"
            params.extend([term, term, term])
        if category:
            sql += " AND v.category = %s"
            params.append(category)
        if max_price:
            try:
                sql += " AND v.price <= %s"
                params.append(float(max_price))
            except ValueError:
                flash("El precio mÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡ximo debe ser un nÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Âºmero.", "error")
        sql += " ORDER BY CASE WHEN v.featured = 1 AND v.featured_until > CURRENT_TIMESTAMP THEN 1 ELSE 0 END DESC, v.created_at DESC" 
        with get_db() as db:
            vehicles = db.execute(sql, params).fetchall()
        return render_template(
            "index.html", vehicles=vehicles, query=query,
            selected_category=category, max_price=max_price,
            selected_province=province, provinces=PROVINCES
        )

    # Visitantes: la consulta obtiene los datos publicos de los vehiculos.
    sql = """
        SELECT v.id, v.brand, v.model, v.neighborhood, v.province, v.location,
        v.price, v.category, v.year, v.kilometers, v.accepts_trade,
        v.trade_details,
        CASE WHEN v.featured = 1 AND v.featured_until IS NOT NULL
             AND v.featured_until > CURRENT_TIMESTAMP
             THEN 1 ELSE 0 END AS is_featured_active,
        (SELECT filename FROM vehicle_photos p
             WHERE p.vehicle_id = v.id ORDER BY p.is_cover DESC, p.id LIMIT 1) AS photo
        FROM vehicles v
        WHERE v.status = 'published'
    """
    params = []
    if province:
        sql += " AND v.province = %s"
        params.append(province)
    if query:
        sql += " AND (v.brand ILIKE %s OR v.model ILIKE %s OR v.location ILIKE %s)"
        term = f"%{query}%"
        params.extend([term, term, term])
    if category:
        sql += " AND v.category = %s"
        params.append(category)
    if max_price:
        try:
            sql += " AND v.price <= %s"
            params.append(float(max_price))
        except ValueError:
            flash("El precio máximo debe ser un número.", "error")
    sql += " ORDER BY CASE WHEN v.featured = 1 AND v.featured_until > CURRENT_TIMESTAMP THEN 1 ELSE 0 END DESC, v.created_at DESC" 
    with get_db() as db:
        vehicles = db.execute(sql, params).fetchall()
    return render_template(
        "index.html", vehicles=vehicles, query=query,
        selected_category=category, max_price=max_price,
        selected_province=province, provinces=PROVINCES
    )



@app.route("/compartir/vehiculo/<int:vehicle_id>")
def share_vehicle(vehicle_id):
    with get_db() as db:
        vehicle = db.execute(
            """
            SELECT v.id, v.brand, v.model, v.year, v.price,
                   v.province, v.neighborhood, v.location,
                   (SELECT filename FROM vehicle_photos p
                    WHERE p.vehicle_id = v.id
                    ORDER BY p.is_cover DESC, p.id LIMIT 1) AS photo
            FROM vehicles v
            WHERE v.id = %s AND v.status = 'published'
            """,
            (vehicle_id,)
        ).fetchone()

    if vehicle is None:
        abort(404)

    vehicle["share_location"] = (
        f"{vehicle['province']}, {vehicle['neighborhood']}"
        if vehicle["province"] and vehicle["neighborhood"]
        else vehicle["province"] or vehicle["location"]
    )

    if vehicle["photo"]:
        image_url = get_public_photo_url(vehicle["photo"])
    else:
        image_url = url_for(
            "static",
            filename="icono-automatchcba-preview.jpg",
            _external=True,
            _scheme="https"
        )

    return render_template(
        "share_vehicle.html",
        vehicle=vehicle,
        image_url=image_url
    )


@app.route("/compartir/inmueble/<int:property_id>")
def share_property(property_id):
    with get_db() as db:
        property_row = db.execute(
            """SELECT * FROM properties
               WHERE id = %s AND status = 'published'""",
            (property_id,),
        ).fetchone()
        if property_row is None:
            abort(404)
        photos = db.execute("""
            SELECT id, filename, is_cover
            FROM property_photos
            WHERE property_id = %s
            ORDER BY id
        """, (property_id,)).fetchall()

    photo = next(
        (item for item in photos if item["is_cover"]),
        photos[0] if photos else None,
    )
    if photo:
        image_url = get_public_photo_url(photo["filename"])
    else:
        image_url = url_for(
            "static",
            filename="icono-automatchcba-preview.jpg",
            _external=True,
            _scheme="https",
        )

    return render_template(
        "share_property.html",
        property=property_row,
        image_url=image_url,
    )



def get_form_csrf_token():
    token = session.get("form_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["form_csrf_token"] = token
    return token


def verify_form_csrf():
    token = session.get("form_csrf_token")
    enviado = request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(token, enviado):
        abort(400)


def is_safe_local_redirect(destination):
    if not destination or not destination.startswith("/") or "\\" in destination:
        return False
    parsed = urlsplit(destination)
    return not parsed.scheme and not parsed.netloc and not parsed.path.startswith("//")

@app.route("/vehiculo/<int:vehicle_id>/favorito", methods=["POST"])
@login_required
def toggle_favorite(vehicle_id):
    verify_form_csrf()
    user_id = session.get("user_id")

    with get_db() as db:
        vehicle = db.execute(
            "SELECT id FROM vehicles WHERE id = %s AND status = 'published'",
            (vehicle_id,)
        ).fetchone()

        if not vehicle:
            abort(404)

        existing = db.execute(
            "SELECT 1 FROM favorites WHERE user_id = %s AND vehicle_id = %s",
            (user_id, vehicle_id)
        ).fetchone()

        if existing:
            db.execute(
                "DELETE FROM favorites WHERE user_id = %s AND vehicle_id = %s",
                (user_id, vehicle_id)
            )
            flash("Vehiculo eliminado de favoritos.", "success")
        else:
            db.execute(
                "INSERT INTO favorites (user_id, vehicle_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (user_id, vehicle_id)
            )
            flash("Vehiculo guardado en favoritos.", "success")

    destino = request.form.get("next", "")
    if destino.startswith("/") and not destino.startswith("//"):
        return redirect(destino)
    return redirect(url_for("index"))

@app.route("/favoritos")
@login_required
def favorites():
    user_id = session.get("user_id")

    with get_db() as db:
        vehicles = db.execute(
            """
            SELECT v.*,
                CASE WHEN v.featured = 1
                     AND v.featured_until IS NOT NULL
                     AND v.featured_until > CURRENT_TIMESTAMP
                     THEN 1 ELSE 0 END AS is_featured_active,
                (SELECT filename FROM vehicle_photos p
                 WHERE p.vehicle_id = v.id
                 ORDER BY p.is_cover DESC, p.id LIMIT 1) AS photo
            FROM favorites f
            JOIN vehicles v ON v.id = f.vehicle_id
            WHERE f.user_id = %s
              AND v.status = 'published'
            ORDER BY f.created_at DESC
            """,
            (user_id,)
        ).fetchall()

    return render_template("favorites.html", vehicles=vehicles)


def ensure_vehicle_checks_table(db):
    ensure_vehicles_plate_column(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS vehicle_sale_checks (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            plate VARCHAR(8) NOT NULL,
            vehicle_type VARCHAR(20) NOT NULL DEFAULT '',
            description VARCHAR(120) NOT NULL DEFAULT '',
            jurisdiction VARCHAR(120) NOT NULL DEFAULT '',
            linked_vehicle_id BIGINT REFERENCES vehicles(id) ON DELETE SET NULL,
            registration_province VARCHAR(80) NOT NULL DEFAULT '',
            declared_value NUMERIC(14,2),
            result_brand VARCHAR(80) NOT NULL DEFAULT '',
            result_model VARCHAR(120) NOT NULL DEFAULT '',
            result_type VARCHAR(80) NOT NULL DEFAULT '',
            result_year_origin VARCHAR(80) NOT NULL DEFAULT '',
            table_value NUMERIC(14,2),
            final_declared_value NUMERIC(14,2),
            transfer_cost NUMERIC(14,2),
            tax_status VARCHAR(20) NOT NULL DEFAULT 'pending',
            tax_notes TEXT NOT NULL DEFAULT '',
            tax_checked_at DATE,
            domain_status VARCHAR(20) NOT NULL DEFAULT 'pending',
            domain_notes TEXT NOT NULL DEFAULT '',
            domain_checked_at DATE,
            fines_status VARCHAR(20) NOT NULL DEFAULT 'pending',
            fines_notes TEXT NOT NULL DEFAULT '',
            fines_checked_at DATE,
            police_status VARCHAR(20) NOT NULL DEFAULT 'pending',
            police_notes TEXT NOT NULL DEFAULT '',
            police_checked_at DATE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, plate)
        )
    """)
    for column, definition in (
        ("registration_province", "VARCHAR(80) NOT NULL DEFAULT ''"),
        ("linked_vehicle_id", "BIGINT REFERENCES vehicles(id) ON DELETE SET NULL"),
        ("declared_value", "NUMERIC(14,2)"),
        ("result_brand", "VARCHAR(80) NOT NULL DEFAULT ''"),
        ("result_model", "VARCHAR(120) NOT NULL DEFAULT ''"),
        ("result_type", "VARCHAR(80) NOT NULL DEFAULT ''"),
        ("result_year_origin", "VARCHAR(80) NOT NULL DEFAULT ''"),
        ("table_value", "NUMERIC(14,2)"),
        ("final_declared_value", "NUMERIC(14,2)"),
        ("transfer_cost", "NUMERIC(14,2)"),
    ):
        db.execute(
            f"ALTER TABLE vehicle_sale_checks ADD COLUMN IF NOT EXISTS {column} {definition}"
        )


def parse_optional_amount(value):
    value = (value or "").strip()
    if not value:
        return None
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0:
        raise InvalidOperation
    return amount


def _normalized_text(value):
    import unicodedata
    value = re.sub(r"[*_`]+", "", value or "").strip().casefold()
    return "".join(
        char for char in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(char)
    )


def _extract_dnrpa_field(section, label):
    wanted = _normalized_text(label)
    lines = section.splitlines()
    for line_index, line in enumerate(lines):
        cells = [cell.strip() for cell in re.split(r"\s*\|\s*|\t+", line.strip().strip("|"))]
        for index, cell in enumerate(cells):
            if _normalized_text(cell).rstrip(":") == wanted:
                for value in cells[index + 1:]:
                    if value.strip():
                        return value.strip().strip("|")
                for next_line in lines[line_index + 1:line_index + 4]:
                    value = next_line.strip().strip("|").strip()
                    if value and not re.fullmatch(r"[-:|\s]+", value):
                        return value

    stop_labels = r"Valor\s+Declarado|Provincia\s+Radicaci[oó]n|Marca|Modelo|Tipo|Año\s*/\s*Origen|Valor\s+Tabla"
    label_pattern = re.escape(label).replace(r"\ ", r"\s+")
    pattern = re.compile(
        rf"(?i){label_pattern}:?\s*(.*?)(?=\s+(?:{stop_labels})\b|$)"
    )
    for line in section.splitlines():
        match = pattern.search(line.strip().strip("|"))
        if match and match.group(1).strip(" |:"):
            return match.group(1).strip(" |:")
    return None


def _parse_dnrpa_amount(value):
    if not value:
        return None
    match = re.search(r"-?\s*\$?\s*\d[\d.]*,\d{2}", value)
    if not match:
        match = re.search(r"-?\s*\$?\s*\d[\d.]*", value)
    if not match:
        return None
    normalized = match.group(0).replace("$", "").replace(" ", "")
    if "," in normalized:
        normalized = normalized.replace(".", "").replace(",", ".")
    else:
        normalized = normalized.replace(".", "")
    try:
        return Decimal(normalized)
    except InvalidOperation:
        return None


def parse_dnrpa_pasted_results(text):
    """Extrae los datos de una única consulta completa del estimador DNRPA."""
    if not text or not text.strip():
        raise ValueError("Pegá el resultado completo de una consulta del estimador DNRPA.")

    declared_value = _parse_dnrpa_amount(
        _extract_dnrpa_field(text, "Valor Declarado")
    )
    table_value = _parse_dnrpa_amount(
        _extract_dnrpa_field(text, "Valor Tabla")
    )
    if table_value is None:
        raise ValueError("No pude encontrar el valor de tabla en la consulta.")

    budget_match = re.search(r"(?i)presupuesto", text)
    if not budget_match:
        raise ValueError("No encontré la sección Presupuesto en la consulta.")
    budget_text = text[budget_match.start():]
    money_values = re.findall(r"-?\s*\$\s*\d[\d.]*,\d{2}", budget_text)
    transfer_cost = _parse_dnrpa_amount(money_values[-1]) if money_values else None
    if transfer_cost is None:
        raise ValueError("No pude identificar el costo total final del presupuesto.")

    year_origin = _extract_dnrpa_field(text, "Año / Origen") or ""
    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", year_origin)
    year_only = year_match.group(1) if year_match else year_origin.strip()

    vehicle = {
        "brand": _extract_dnrpa_field(text, "Marca") or "",
        "model": _extract_dnrpa_field(text, "Modelo") or "",
        "type": _extract_dnrpa_field(text, "Tipo") or "",
        "year_origin": year_only,
        "registration_province": _extract_dnrpa_field(text, "Provincia Radicación") or "",
        "first_declared_value": declared_value,
        "table_value": table_value,
        "final_declared_value": declared_value,
        "transfer_cost": transfer_cost,
    }
    if not all(vehicle[key] for key in ("brand", "model", "type", "year_origin", "registration_province")):
        raise ValueError("No pude encontrar provincia, marca, modelo, tipo y año. Revisá que hayas copiado la consulta completa.")
    return vehicle


CHECK_STATUSES = {"pending", "clear", "debt", "requested", "verified", "not_applicable"}


@app.route("/admin/chequeos", methods=["GET", "POST"])
@app.route("/admin/chequeos/<int:check_id>", methods=["GET", "POST"])
@login_required
def sale_checks(check_id=None):
    user = current_user()
    if not user or user["role"] != "admin":
        abort(403)
    user_id = user["id"]
    if request.method == "POST":
        verify_form_csrf()
        action = request.form.get("action", "create")
        with get_db() as db:
            ensure_vehicle_checks_table(db)
            if action == "create" and check_id is None:
                plate = normalize_vehicle_plate(request.form.get("plate", "")) or ""
                province = request.form.get("registration_province", "").strip()
                linked_vehicle_id = request.form.get("linked_vehicle_id", "").strip()
                try:
                    linked_vehicle_id = int(linked_vehicle_id) if linked_vehicle_id else None
                except ValueError:
                    linked_vehicle_id = -1
                if linked_vehicle_id is None and plate:
                    matching_vehicle = db.execute("""
                        SELECT id FROM vehicles
                        WHERE UPPER(REGEXP_REPLACE(COALESCE(plate, ''), '[^A-Z0-9]', '', 'g')) = %s
                          AND status = 'published'
                        ORDER BY id DESC LIMIT 1
                    """, (plate,)).fetchone()
                    if matching_vehicle:
                        linked_vehicle_id = matching_vehicle["id"]
                try:
                    declared_value = parse_optional_amount(request.form.get("declared_value"))
                except InvalidOperation:
                    declared_value = None
                if not 5 <= len(plate) <= 8:
                    flash("Ingresá una patente válida (entre 5 y 8 letras o números).", "error")
                elif province not in PROVINCES:
                    flash("Seleccioná una provincia de radicación válida.", "error")
                elif declared_value is None or declared_value <= 0:
                    flash("Ingresá un valor declarado válido.", "error")
                elif linked_vehicle_id is not None and not db.execute(
                    "SELECT 1 FROM vehicles WHERE id=%s AND status='published'",
                    (linked_vehicle_id,)
                ).fetchone():
                    flash("Elegí una publicación que siga activa.", "error")
                else:
                    cursor = db.execute("""
                            INSERT INTO vehicle_sale_checks
                                (user_id, plate, vehicle_type, description, jurisdiction,
                                 registration_province, declared_value, linked_vehicle_id)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (user_id, plate) DO NOTHING
                            RETURNING id
                        """, (user_id, plate,
                              request.form.get("vehicle_type", "").strip()[:20],
                              request.form.get("description", "").strip()[:120],
                              request.form.get("jurisdiction", "").strip()[:120],
                              province, declared_value, linked_vehicle_id))
                    if cursor.fetchone():
                        flash("Patente guardada en tus chequeos.", "success")
                    else:
                        flash("Esa patente ya está en tu lista.", "error")
            elif action == "update" and check_id is not None:
                valid = True
                fields = ("tax", "domain", "fines", "police")
                values = []
                for field in fields:
                    status = request.form.get(f"{field}_status", "pending")
                    if status not in CHECK_STATUSES:
                        valid = False
                        break
                    values.extend((status, request.form.get(f"{field}_notes", "").strip()[:3000],
                                   request.form.get(f"{field}_checked_at") or None))
                try:
                    amounts = tuple(parse_optional_amount(request.form.get(field)) for field in (
                        "table_value", "final_declared_value", "transfer_cost"
                    ))
                except InvalidOperation:
                    amounts = None
                    valid = False
                province = request.form.get("registration_province", "").strip()
                if province and province not in PROVINCES:
                    valid = False
                linked_vehicle_id = request.form.get("linked_vehicle_id", "").strip()
                try:
                    linked_vehicle_id = int(linked_vehicle_id) if linked_vehicle_id else None
                except ValueError:
                    linked_vehicle_id = -1
                    valid = False
                if linked_vehicle_id is not None and linked_vehicle_id != -1 and not db.execute(
                    "SELECT 1 FROM vehicles WHERE id=%s AND status='published'",
                    (linked_vehicle_id,)
                ).fetchone():
                    valid = False
                if valid:
                    values.extend((
                        request.form.get("jurisdiction", "").strip()[:120],
                        province,
                        linked_vehicle_id,
                        request.form.get("result_brand", "").strip()[:80],
                        request.form.get("result_model", "").strip()[:120],
                        request.form.get("result_type", "").strip()[:80],
                        request.form.get("result_year_origin", "").strip()[:80],
                        *amounts,
                        check_id,
                    ))
                    db.execute("""
                        UPDATE vehicle_sale_checks SET
                            tax_status=%s, tax_notes=%s, tax_checked_at=%s,
                            domain_status=%s, domain_notes=%s, domain_checked_at=%s,
                            fines_status=%s, fines_notes=%s, fines_checked_at=%s,
                            police_status=%s, police_notes=%s, police_checked_at=%s,
                            jurisdiction=%s, registration_province=%s,
                            linked_vehicle_id=%s,
                            result_brand=%s, result_model=%s, result_type=%s,
                            result_year_origin=%s, table_value=%s,
                            final_declared_value=%s, transfer_cost=%s,
                            updated_at=CURRENT_TIMESTAMP
                        WHERE id=%s
                    """, values)
                    flash("Chequeo actualizado.", "success")
                else:
                    flash("El estado elegido no es válido.", "error")
            elif action == "save_dnrpa_text" and check_id is not None:
                vehicle = db.execute(
                    "SELECT id, declared_value FROM vehicle_sale_checks WHERE id=%s",
                    (check_id,)
                ).fetchone()
                if not vehicle:
                    abort(404)
                pasted_text = request.form.get("dnrpa_results", "").strip()
                if len(pasted_text) > 200000:
                    flash("El texto pegado es demasiado largo.", "error")
                else:
                    try:
                        result = parse_dnrpa_pasted_results(pasted_text)
                    except ValueError as error:
                        flash(str(error), "error")
                    else:
                        if (vehicle["declared_value"] is not None
                                and result["first_declared_value"] is not None
                                and vehicle["declared_value"] != result["first_declared_value"]):
                            flash("El valor declarado de la consulta no coincide con el guardado en la ficha.", "error")
                        else:
                            db.execute("""
                                UPDATE vehicle_sale_checks SET
                                    registration_province=%s,
                                    result_brand=%s, result_model=%s, result_type=%s,
                                    result_year_origin=%s, table_value=%s,
                                    final_declared_value=%s, transfer_cost=%s,
                                    updated_at=CURRENT_TIMESTAMP
                                WHERE id=%s
                            """, (
                                result["registration_province"],
                                result["brand"], result["model"], result["type"],
                                result["year_origin"], result["table_value"],
                                result["final_declared_value"], result["transfer_cost"], check_id
                            ))
                            flash("Datos de la consulta DNRPA guardados en la ficha.", "success")
            elif action == "delete" and check_id is not None:
                db.execute("DELETE FROM vehicle_sale_checks WHERE id=%s", (check_id,))
                flash("Patente eliminada de tus chequeos.", "success")
        return redirect(url_for("sale_checks", check_id=check_id) if check_id is not None and action != "delete" else url_for("sale_checks"))

    with get_db() as db:
        ensure_vehicle_checks_table(db)
        if check_id is not None:
            record = db.execute("""
                SELECT c.*, v.id AS resolved_vehicle_id,
                       v.brand AS linked_brand, v.model AS linked_model,
                       (SELECT p.filename FROM vehicle_photos p
                        WHERE p.vehicle_id=v.id
                        ORDER BY p.is_cover DESC, p.id LIMIT 1) AS linked_photo
                FROM vehicle_sale_checks c
                LEFT JOIN vehicles v ON v.id=COALESCE(
                    c.linked_vehicle_id,
                    (SELECT v2.id FROM vehicles v2
                     WHERE UPPER(REGEXP_REPLACE(COALESCE(v2.plate, ''), '[^A-Z0-9]', '', 'g')) = c.plate
                       AND v2.status='published'
                     ORDER BY v2.id DESC LIMIT 1)
                ) AND v.status='published'
                WHERE c.id=%s
            """, (check_id,)).fetchone()
            if not record:
                abort(404)
            item = dict(record)
            item["cover_photo_url"] = get_public_photo_url(item["linked_photo"]) if item.get("linked_photo") else None
            checks = [item]
        else:
            checks = db.execute("""
                SELECT c.*, v.id AS resolved_vehicle_id,
                       v.brand AS linked_brand, v.model AS linked_model,
                       (SELECT p.filename FROM vehicle_photos p
                        WHERE p.vehicle_id=v.id
                        ORDER BY p.is_cover DESC, p.id LIMIT 1) AS linked_photo
                FROM vehicle_sale_checks c
                LEFT JOIN vehicles v ON v.id=COALESCE(
                    c.linked_vehicle_id,
                    (SELECT v2.id FROM vehicles v2
                     WHERE UPPER(REGEXP_REPLACE(COALESCE(v2.plate, ''), '[^A-Z0-9]', '', 'g')) = c.plate
                       AND v2.status='published'
                     ORDER BY v2.id DESC LIMIT 1)
                ) AND v.status='published'
                ORDER BY c.updated_at DESC, c.id DESC
            """).fetchall()
            checks = [dict(item) for item in checks]
            for item in checks:
                item["cover_photo_url"] = get_public_photo_url(item["linked_photo"]) if item.get("linked_photo") else None
        published_vehicles = db.execute("""
            SELECT id, brand, model, year FROM vehicles
            WHERE status='published' ORDER BY brand, model, year DESC, id DESC
        """).fetchall()
    template = "sale_checks.html" if check_id is not None else "sale_check_list.html"
    return render_template(
        template, checks=checks, provinces=PROVINCES,
        published_vehicles=published_vehicles, detail_mode=check_id is not None,
        csrf_token=get_form_csrf_token()
    )

@app.route("/registro", methods=["GET", "POST"])
def register():
    next_url = request.args.get("next", "")
    if not is_safe_local_redirect(next_url):
        next_url = ""
    publication_registration = next_url == url_for("publish")
    property_publication_registration = (
        next_url == url_for("property_publish")
    )

    if session.get("user_id"):
        return redirect(next_url or url_for("index"))
    if request.method == "POST":
        verify_form_csrf()
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        confirmation = request.form.get("password_confirmation", "")

        if not name or not email or not phone or not password:
            flash("CompletÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡ todos los campos obligatorios.", "error")
        elif len(password) < 8:
            flash("La contraseÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â±a debe tener al menos 8 caracteres.", "error")
        elif password != confirmation:
            flash("Las contraseÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â±as no coinciden.", "error")
        else:
            try:
                with get_db() as db:
                    cursor = db.execute(
                        "INSERT INTO users (name, email, phone, password_hash) VALUES (%s, %s, %s, %s) RETURNING id",
                        (name, email, phone, generate_password_hash(password))
                    )
                    session.clear()
                    session["user_id"] = cursor.fetchone()["id"]
                flash("Tu cuenta fue creada correctamente. ÃƒÆ’Ã†â€™ÃƒÂ¢Ã¢â€šÂ¬Ã…Â¡ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡Bienvenido a AUTOMATCH!", "success")
                return redirect(next_url or url_for("index"))
            except psycopg.IntegrityError:
                flash("Ya existe una cuenta registrada con ese correo electrÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³nico.", "error")
    return render_template(
        "register.html",
        csrf_token=get_form_csrf_token(),
        next_url=next_url,
        publication_registration=publication_registration,
        property_publication_registration=property_publication_registration,
    )


@app.route("/ingresar", methods=["GET", "POST"])
def login():
    next_url = request.args.get("next", "")
    if not is_safe_local_redirect(next_url):
        next_url = ""

    if session.get("user_id"):
        return redirect(next_url or url_for("index"))
    if request.method == "POST":
        verify_form_csrf()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with get_db() as db:
            user = db.execute("SELECT * FROM users WHERE email = %s", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            session.permanent = request.form.get("remember_me") == "on"
            return redirect(next_url or url_for("index"))
        flash("El correo electrÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³nico o la contraseÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â±a son incorrectos.", "error")
    return render_template(
        "login.html",
        csrf_token=get_form_csrf_token(),
        next_url=next_url,
    )


@app.route("/salir", methods=["POST"])
@login_required
def logout():
    verify_form_csrf()
    session.clear()
    flash("Cerraste tu sesiÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³n correctamente.", "success")
    return redirect(url_for("index"))


@app.route("/publicar", methods=["GET", "POST"])
def publish():
    if not session.get("user_id"):
        return redirect(url_for("register", next=url_for("publish")))

    user_context = current_user()
    is_admin = bool(user_context and user_context["role"] == "admin")

    if request.method == "POST":
        verify_form_csrf()
        estimator_data = None
        if is_admin:
            pasted_estimator = request.form.get("estimator_results", "").strip()
            if pasted_estimator:
                if len(pasted_estimator) > 200000:
                    flash("El texto del estimador es demasiado largo.", "error")
                    return redirect(url_for("publish"))
                try:
                    estimator_data = parse_dnrpa_pasted_results(pasted_estimator)
                except ValueError as error:
                    flash(str(error), "error")
                    return redirect(url_for("publish"))

        plate = normalize_vehicle_plate(request.form.get("plate", ""))
        try:
            owner_payout = parse_optional_amount(request.form.get("owner_payout"))
        except InvalidOperation:
            owner_payout = None
        owner_name = request.form.get("owner_name", "").strip() or None
        owner_phone = request.form.get("owner_phone", "").strip() or None
        owner_dni = request.form.get("owner_dni", "").strip() or None
        brand_field = request.form.get("brand", "").strip()
        model_field = request.form.get("model", "").strip()
        year_field = request.form.get("year", "").strip()
        category_field = request.form.get("category", "").strip()
        province = request.form.get("province", "").strip()
        neighborhood = request.form.get("neighborhood", "").strip()

        if estimator_data:
            brand_field = estimator_data["brand"]
            model_field = estimator_data["model"]
            year_field = estimator_data["year_origin"]
            province_from_estimator = estimator_data["registration_province"]
            province_match = next(
                (item for item in PROVINCES
                 if _normalized_text(item) == _normalized_text(province_from_estimator)),
                None
            )
            if not province_match:
                flash("La provincia del estimador no coincide con las provincias disponibles.", "error")
                return redirect(url_for("publish"))
            province = province_match
            vehicle_type = _normalized_text(estimator_data["type"])
            if "moto" in vehicle_type:
                category_field = "Moto"
            elif "camioneta" in vehicle_type or "pick up" in vehicle_type or "pickup" in vehicle_type:
                category_field = "Camioneta"
            elif "furgon" in vehicle_type or "utilitario" in vehicle_type:
                category_field = "Utilitario"
            elif "camion" in vehicle_type:
                category_field = "Camión"
            elif "auto" in vehicle_type or "sedan" in vehicle_type or "hatch" in vehicle_type:
                category_field = "Auto"
            else:
                category_field = "Otro"

        if not plate:
            flash("Ingresá una patente válida de entre 5 y 8 letras o números.", "error")
            return redirect(url_for("publish"))
        if owner_payout is None or owner_payout <= 0:
            flash("Ingresá un valor válido a pagar al titular.", "error")
            return redirect(url_for("publish"))

        if province not in PROVINCES:
            flash("Selecciona una provincia valida.", "error")
            return redirect(url_for("publish"))

        location = f"{province}, {neighborhood}" if neighborhood else province

        required_values = [category_field, brand_field, model_field, year_field, request.form.get("price", "").strip()]
        missing = [value for value in required_values if not value]
        if missing:
            flash("CompletÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡ todos los campos obligatorios.", "error")
            return redirect(url_for("publish"))

        try:
            year = int(year_field)
            price = float(request.form["price"])
            kilometers = int(request.form.get("kilometers") or 0)
            if year < 1900 or year > 2100 or price <= 0 or kilometers < 0:
                raise ValueError
        except ValueError:
            flash("RevisÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡ el aÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â±o, el precio y los kilÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³metros.", "error")
            return redirect(url_for("publish"))

        fotografias = []

        for photo in request.files.getlist("photos"):
            if photo and photo.filename:
                tipo_mime = validar_fotografia(photo, photo.filename)

                if not tipo_mime:
                    flash(
                        "Una o mas fotografias no son validas. "
                        "Usa imagenes JPG, PNG o WEBP autenticas.",
                        "error"
                    )
                    return redirect(url_for("publish"))

                fotografias.append((photo, tipo_mime))

        accepts_trade = 1 if request.form.get("accepts_trade") == "on" else 0
        archivos_subidos = []

        try:
            with get_db() as db:
                ensure_vehicles_plate_column(db)
                user = db.execute(
                    "SELECT name, email, phone FROM users WHERE id = %s",
                    (session["user_id"],)
                ).fetchone()

                if not user:
                    flash("No se pudieron obtener los datos de tu cuenta.", "error")
                    return redirect(url_for("publish"))

                cursor = db.execute("""
                    INSERT INTO vehicles
                    (category, brand, model, plate, owner_payout, owner_name, owner_phone, owner_dni, estimator_table_value, estimator_transfer_cost, estimator_year_origin, year, kilometers, price, province, location, neighborhood,
                     description, contact_name, whatsapp, email, accepts_trade,
                     trade_details, user_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
                """, (
                    category_field,
                    brand_field,
                    model_field,
                    plate,
                    owner_payout,
                    owner_name,
                    owner_phone,
                    owner_dni,
                    estimator_data["table_value"] if estimator_data else None,
                    estimator_data["transfer_cost"] if estimator_data else None,
                    estimator_data["year_origin"] if estimator_data else None,
                    year, kilometers, price,
                    province,
                    location,
                    neighborhood,
                    request.form.get("description", "").strip(),
                    user["name"],
                    user["phone"],
                    user["email"],
                    accepts_trade,
                    request.form.get("trade_details", "").strip(),
                    session["user_id"]
                ))
                vehicle_id = cursor.fetchone()["id"]

                for indice, (photo, tipo_mime) in enumerate(fotografias):
                    extension = photo.filename.rsplit(".", 1)[1].lower()
                    filename = secure_filename(f"{uuid4().hex}.{extension}")

                    archivos_subidos.append(filename)
                    upload_photo_to_storage(photo, filename, tipo_mime)

                    db.execute(
                        """INSERT INTO vehicle_photos
                           (vehicle_id, filename, is_cover)
                           VALUES (%s, %s, %s)""",
                        (vehicle_id, filename, indice == 0)
                    )

        except Exception:
            app.logger.exception("Error al publicar vehiculo o subir fotografias.")

            for filename in archivos_subidos:
                try:
                    delete_photo_from_storage(filename)
                except Exception:
                    app.logger.exception(
                        "No se pudo eliminar la fotografia %s de Supabase.",
                        filename
                    )

            flash(
                "No se pudo completar la publicacion. Intenta nuevamente.",
                "error"
            )
            return redirect(url_for("publish"))

        flash("ÃƒÆ’Ã†â€™ÃƒÂ¢Ã¢â€šÂ¬Ã…Â¡ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡Tu vehÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â­culo ya estÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡ publicado en AUTOMATCH!", "success")
        return redirect(url_for("vehicle_detail", vehicle_id=vehicle_id))
    return render_template(
        "publish.html",
        csrf_token=get_form_csrf_token(),
        provinces=PROVINCES,
        is_admin=is_admin
    )


@app.route("/inmuebles")
def property_catalog():
    property_type = request.args.get("property_type", "").strip()
    operation = request.args.get("operation", "").strip()
    province = request.args.get("province", "").strip()
    locality = request.args.get("locality", "").strip()
    minimum_price = request.args.get("minimum_price", "").strip()
    maximum_price = request.args.get("maximum_price", "").strip()
    bedrooms = request.args.get("bedrooms", "").strip()

    if property_type and property_type not in PROPERTY_TYPES:
        flash("El tipo de propiedad seleccionado no es válido.", "error")
        property_type = ""
    if operation and operation not in PROPERTY_OPERATIONS:
        flash("La operación seleccionada no es válida.", "error")
        operation = ""
    if province and province not in PROPERTY_PROVINCES:
        flash("La provincia seleccionada no es válida.", "error")
        province = ""
    if len(locality) > 120:
        flash("La localidad no puede superar 120 caracteres.", "error")
        locality = ""

    def filter_price(value, label):
        if not value:
            return None
        try:
            parsed = Decimal(value.replace(",", "."))
        except InvalidOperation:
            flash(f"El precio {label} no es válido.", "error")
            return None
        if (
            not parsed.is_finite()
            or parsed < 0
            or parsed > Decimal("999999999999.99")
        ):
            flash(f"El precio {label} no es válido.", "error")
            return None
        return parsed

    minimum_value = filter_price(minimum_price, "mínimo")
    maximum_value = filter_price(maximum_price, "máximo")
    if (
        minimum_value is not None
        and maximum_value is not None
        and minimum_value > maximum_value
    ):
        flash("El precio mínimo no puede superar al máximo.", "error")
        minimum_value = None
        maximum_value = None
    try:
        bedroom_count = int(bedrooms) if bedrooms else None
        if bedroom_count is not None and not 0 <= bedroom_count <= 99:
            raise ValueError
    except ValueError:
        flash("La cantidad de dormitorios no es válida.", "error")
        bedroom_count = None

    sql = """
        SELECT p.*,
            (SELECT photo.filename FROM property_photos photo
             WHERE photo.property_id = p.id
             ORDER BY photo.is_cover DESC, photo.id
             LIMIT 1) AS photo,
            EXISTS (
                SELECT 1 FROM property_favorites favorite
                WHERE favorite.property_id = p.id
                  AND favorite.user_id = %s
            ) AS is_favorite
        FROM properties p
        WHERE p.status = 'published'
    """
    params = [session.get("user_id")]
    if property_type:
        sql += " AND p.property_type = %s"
        params.append(property_type)
    if operation:
        sql += " AND p.operation = %s"
        params.append(operation)
    if province:
        sql += " AND p.province = %s"
        params.append(province)
    if locality:
        sql += " AND p.locality ILIKE %s"
        params.append(f"%{locality}%")
    if minimum_value is not None:
        sql += " AND p.price >= %s"
        params.append(minimum_value)
    if maximum_value is not None:
        sql += " AND p.price <= %s"
        params.append(maximum_value)
    if bedroom_count is not None:
        sql += " AND p.bedrooms = %s"
        params.append(bedroom_count)
    sql += " ORDER BY p.is_seed_listing DESC, p.created_at DESC"

    with get_db() as db:
        properties = db.execute(sql, params).fetchall()

    return render_template(
        "properties.html",
        properties=properties,
        property_types=PROPERTY_TYPES,
        operations=PROPERTY_OPERATIONS,
        provinces=PROPERTY_PROVINCES,
        selected_property_type=property_type,
        selected_operation=operation,
        selected_province=province,
        selected_locality=locality,
        minimum_price=minimum_price,
        maximum_price=maximum_price,
        selected_bedrooms=bedrooms,
    )


@app.route("/inmueble/<int:property_id>/me-gusta", methods=["POST"])
@login_required
def toggle_property_favorite(property_id):
    verify_form_csrf()
    user_id = session.get("user_id")

    with get_db() as db:
        property_row = db.execute(
            "SELECT id FROM properties WHERE id = %s AND status = 'published'",
            (property_id,),
        ).fetchone()
        if property_row is None:
            abort(404)

        existing = db.execute(
            "SELECT 1 FROM property_favorites WHERE user_id = %s AND property_id = %s",
            (user_id, property_id),
        ).fetchone()
        if existing:
            db.execute(
                "DELETE FROM property_favorites WHERE user_id = %s AND property_id = %s",
                (user_id, property_id),
            )
            flash("Inmueble eliminado de tus favoritos.", "success")
        else:
            db.execute(
                "INSERT INTO property_favorites (user_id, property_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (user_id, property_id),
            )
            flash("Inmueble guardado en tus favoritos.", "success")

    destination = request.form.get("next", "")
    if is_safe_local_redirect(destination):
        return redirect(destination)
    return redirect(url_for("property_catalog"))


@app.route("/inmueble/<int:property_id>")
def property_detail(property_id):
    with get_db() as db:
        property_row = db.execute(
            """SELECT * FROM properties
               WHERE id = %s AND status = 'published'""",
            (property_id,),
        ).fetchone()
        if property_row is None:
            abort(404)
        photos = db.execute("""
            SELECT id, filename, is_cover
            FROM property_photos
            WHERE property_id = %s
            ORDER BY is_cover DESC, id
        """, (property_id,)).fetchall()
        is_favorite = False
        if session.get("user_id"):
            is_favorite = db.execute(
                "SELECT 1 FROM property_favorites WHERE user_id = %s AND property_id = %s",
                (session["user_id"], property_id),
            ).fetchone() is not None

    user = current_user() if session.get("user_id") else None
    can_manage = bool(
        user and (
            user["role"] == "admin"
            or property_row["user_id"] == user["id"]
        )
    )
    return render_template(
        "property_detail.html",
        property=property_row,
        photos=photos,
        is_favorite=is_favorite,
        can_manage=can_manage,
        whatsapp_phone=normalize_property_whatsapp(
            property_row.get("contact_phone")
        ),
    )


@app.route("/publicar-inmueble", methods=["GET", "POST"])
def property_publish():
    if not session.get("user_id"):
        return redirect(url_for(
            "register",
            next=url_for("property_publish"),
        ))

    user = current_user()
    if not user:
        abort(403)

    if request.method == "POST":
        verify_form_csrf()
        try:
            values = parse_property_form(request.form)
            photos = collect_property_photos(request.files.getlist("photos"))
            cover_value = request.form.get("cover_photo_index", "").strip()
            cover_index = None
            if photos:
                try:
                    cover_index = int(cover_value)
                except ValueError:
                    raise ValueError("Seleccioná una fotografía principal.")
                if not 0 <= cover_index < len(photos):
                    raise ValueError(
                        "La fotografía principal seleccionada no es válida."
                    )
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("property_publish"))

        uploaded_files = []
        try:
            with get_db() as db:
                cursor = db.execute("""
                    INSERT INTO properties (
                        user_id, property_type, operation, title, price,
                        currency, province, locality, neighborhood,
                        address_reference, land_surface, covered_surface,
                        land_dimensions, bedrooms, bathrooms, rooms, garage,
                        property_state, services, service_details, documents,
                        document_details, description, contact_name,
                        contact_phone, contact_email, status
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        'published'
                    )
                    RETURNING id
                """, property_insert_values(values, user["id"]))
                property_id = cursor.fetchone()["id"]

                for index, (photo, original_name, mime_type) in enumerate(photos):
                    extension = original_name.rsplit(".", 1)[1].lower()
                    filename = secure_filename(
                        f"inmueble_{uuid4().hex}.{extension}"
                    )
                    uploaded_files.append(filename)
                    upload_photo_to_storage(photo, filename, mime_type)
                    db.execute("""
                        INSERT INTO property_photos
                            (property_id, filename, is_cover)
                        VALUES (%s, %s, %s)
                    """, (property_id, filename, index == cover_index))
        except Exception:
            app.logger.exception("Error al publicar un inmueble.")
            for filename in uploaded_files:
                try:
                    delete_photo_from_storage(filename)
                except Exception:
                    app.logger.exception(
                        "No se pudo limpiar la fotografía nueva %s.",
                        filename,
                    )
            flash(
                "No se pudo completar la publicación. Intentá nuevamente.",
                "error",
            )
            return redirect(url_for("property_publish"))

        flash("El inmueble se publicó correctamente.", "success")
        return redirect(url_for("property_detail", property_id=property_id))

    return render_template(
        "property_form.html",
        property=None,
        photos=[],
        csrf_token=get_form_csrf_token(),
        property_types=PROPERTY_TYPES,
        operations=PROPERTY_OPERATIONS,
        provinces=PROPERTY_PROVINCES,
        property_states=PROPERTY_STATES,
        services=PROPERTY_SERVICES,
        documents=PROPERTY_DOCUMENTS,
    )


@app.route("/inmueble/<int:property_id>/editar", methods=["GET", "POST"])
@login_required
def property_edit(property_id):
    user = current_user()
    if not user:
        abort(403)

    with get_db() as db:
        property_row = db.execute(
            "SELECT * FROM properties WHERE id = %s",
            (property_id,),
        ).fetchone()
    if property_row is None:
        abort(404)
    if user["role"] != "admin" and property_row["user_id"] != user["id"]:
        abort(403)

    if request.method == "POST":
        verify_form_csrf()
        try:
            values = parse_property_form(request.form)
            new_photos = collect_property_photos(request.files.getlist("photos"))
            remove_ids = set()
            for raw_id in request.form.getlist("remove_photo_ids"):
                try:
                    photo_id = int(raw_id)
                except ValueError:
                    raise ValueError(
                        "La fotografía que querés quitar no es válida."
                    )
                if photo_id <= 0:
                    raise ValueError(
                        "La fotografía que querés quitar no es válida."
                    )
                remove_ids.add(photo_id)
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("property_edit", property_id=property_id))

        uploaded_files = []
        removed_files = []
        try:
            with get_db() as db:
                existing_photos = db.execute("""
                    SELECT id, filename, is_cover
                    FROM property_photos
                    WHERE property_id = %s
                    ORDER BY is_cover DESC, id
                    FOR UPDATE
                """, (property_id,)).fetchall()
                existing_by_id = {
                    photo["id"]: photo for photo in existing_photos
                }
                if not remove_ids.issubset(existing_by_id):
                    flash(
                        "Una fotografía seleccionada no pertenece a esta publicación.",
                        "error",
                    )
                    return redirect(url_for(
                        "property_edit",
                        property_id=property_id,
                    ))
                remaining_photos = [
                    photo for photo in existing_photos
                    if photo["id"] not in remove_ids
                ]
                if len(remaining_photos) + len(new_photos) > MAX_PROPERTY_PHOTOS:
                    flash(
                        f"Podés conservar hasta {MAX_PROPERTY_PHOTOS} fotografías por inmueble.",
                        "error",
                    )
                    return redirect(url_for(
                        "property_edit",
                        property_id=property_id,
                    ))

                cover_choice = request.form.get("cover_choice", "").strip()
                selected_existing_id = None
                selected_new_index = None
                if cover_choice.startswith("existing:"):
                    try:
                        selected_existing_id = int(cover_choice.split(":", 1)[1])
                    except ValueError:
                        raise ValueError(
                            "La fotografía principal no es válida."
                        )
                    if selected_existing_id not in existing_by_id:
                        flash(
                            "La fotografía principal seleccionada no está disponible.",
                            "error",
                        )
                        return redirect(url_for(
                            "property_edit",
                            property_id=property_id,
                        ))
                    if selected_existing_id in remove_ids:
                        selected_existing_id = None
                        if remaining_photos:
                            selected_existing_id = next(
                                (
                                    photo["id"] for photo in remaining_photos
                                    if photo["is_cover"]
                                ),
                                remaining_photos[0]["id"],
                            )
                        elif new_photos:
                            selected_new_index = 0
                elif cover_choice.startswith("new:"):
                    try:
                        selected_new_index = int(cover_choice.split(":", 1)[1])
                    except ValueError:
                        raise ValueError(
                            "La fotografía principal no es válida."
                        )
                    if not 0 <= selected_new_index < len(new_photos):
                        raise ValueError(
                            "La fotografía principal no es válida."
                        )
                elif cover_choice:
                    raise ValueError("La fotografía principal no es válida.")
                elif remaining_photos:
                    current_cover = next(
                        (
                            photo for photo in remaining_photos
                            if photo["is_cover"]
                        ),
                        remaining_photos[0],
                    )
                    selected_existing_id = current_cover["id"]
                elif new_photos:
                    selected_new_index = 0

                db.execute("""
                    UPDATE properties SET
                        property_type = %s, operation = %s, title = %s,
                        price = %s, currency = %s, province = %s,
                        locality = %s, neighborhood = %s,
                        address_reference = %s, land_surface = %s,
                        covered_surface = %s, land_dimensions = %s,
                        bedrooms = %s, bathrooms = %s, rooms = %s,
                        garage = %s, property_state = %s, services = %s,
                        service_details = %s, documents = %s,
                        document_details = %s, description = %s,
                        contact_name = %s, contact_phone = %s,
                        contact_email = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                """, property_insert_values(values, user["id"])[1:] + (property_id,))

                for photo_id in remove_ids:
                    photo = existing_by_id[photo_id]
                    db.execute(
                        "DELETE FROM property_photos WHERE id = %s AND property_id = %s",
                        (photo_id, property_id),
                    )
                    removed_files.append(photo["filename"])

                new_photo_ids = []
                for photo, original_name, mime_type in new_photos:
                    extension = original_name.rsplit(".", 1)[1].lower()
                    filename = secure_filename(
                        f"inmueble_{uuid4().hex}.{extension}"
                    )
                    uploaded_files.append(filename)
                    upload_photo_to_storage(photo, filename, mime_type)
                    photo_cursor = db.execute("""
                        INSERT INTO property_photos
                            (property_id, filename, is_cover)
                        VALUES (%s, %s, FALSE)
                        RETURNING id
                    """, (property_id, filename))
                    new_photo_ids.append(photo_cursor.fetchone()["id"])

                db.execute("""
                    UPDATE property_photos
                    SET is_cover = FALSE
                    WHERE property_id = %s
                """, (property_id,))
                cover_photo_id = selected_existing_id
                if selected_new_index is not None:
                    cover_photo_id = new_photo_ids[selected_new_index]
                if cover_photo_id is not None:
                    db.execute("""
                        UPDATE property_photos
                        SET is_cover = TRUE
                        WHERE id = %s AND property_id = %s
                    """, (cover_photo_id, property_id))

        except ValueError as error:
            for filename in uploaded_files:
                try:
                    delete_photo_from_storage(filename)
                except Exception:
                    app.logger.exception(
                        "No se pudo limpiar la fotografía nueva %s.",
                        filename,
                    )
            if uploaded_files:
                app.logger.exception(
                    "Error de almacenamiento al editar el inmueble %s.",
                    property_id,
                )
                flash(
                    "No se pudo guardar la edición. Intentá nuevamente.",
                    "error",
                )
            else:
                flash(str(error), "error")
            return redirect(url_for("property_edit", property_id=property_id))
        except Exception:
            app.logger.exception("Error al editar el inmueble %s.", property_id)
            for filename in uploaded_files:
                try:
                    delete_photo_from_storage(filename)
                except Exception:
                    app.logger.exception(
                        "No se pudo limpiar la fotografía nueva %s.",
                        filename,
                    )
            flash(
                "No se pudo guardar la edición. Intentá nuevamente.",
                "error",
            )
            return redirect(url_for("property_edit", property_id=property_id))

        for filename in removed_files:
            if (
                not filename
                or Path(filename).name != filename
                or not filename.startswith("inmueble_")
            ):
                continue
            try:
                with get_db() as db:
                    reference_count = db.execute("""
                        SELECT
                            (SELECT COUNT(*) FROM vehicle_photos
                             WHERE filename = %s) +
                            (SELECT COUNT(*) FROM property_photos
                             WHERE filename = %s) AS count
                    """, (filename, filename)).fetchone()["count"]
                if reference_count == 0:
                    delete_photo_from_storage(filename)
            except Exception:
                app.logger.exception(
                    "No se pudo eliminar la fotografía %s de Supabase Storage.",
                    filename,
                )

        flash("El inmueble se actualizó correctamente.", "success")
        return redirect(url_for("property_detail", property_id=property_id))

    with get_db() as db:
        photos = db.execute("""
            SELECT id, filename, is_cover
            FROM property_photos
            WHERE property_id = %s
            ORDER BY is_cover DESC, id
        """, (property_id,)).fetchall()
    return render_template(
        "property_form.html",
        property=property_row,
        photos=photos,
        csrf_token=get_form_csrf_token(),
        property_types=PROPERTY_TYPES,
        operations=PROPERTY_OPERATIONS,
        provinces=PROPERTY_PROVINCES,
        property_states=PROPERTY_STATES,
        services=PROPERTY_SERVICES,
        documents=PROPERTY_DOCUMENTS,
    )


@app.route("/inmueble/<int:property_id>/eliminar", methods=["POST"])
@login_required
def property_delete(property_id):
    verify_form_csrf()
    user = current_user()
    if not user:
        abort(403)

    with get_db() as db:
        property_row = db.execute(
            "SELECT id, user_id, is_seed_listing FROM properties WHERE id = %s",
            (property_id,),
        ).fetchone()
        if property_row is None:
            abort(404)
        if user["role"] != "admin" and property_row["user_id"] != user["id"]:
            abort(403)
        photos = db.execute(
            "SELECT filename FROM property_photos WHERE property_id = %s",
            (property_id,),
        ).fetchall()
        if property_row["is_seed_listing"]:
            db.execute("""
                UPDATE properties
                SET status = 'suspended', updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (property_id,))
            db.execute(
                "DELETE FROM property_photos WHERE property_id = %s",
                (property_id,),
            )
        else:
            db.execute("DELETE FROM properties WHERE id = %s", (property_id,))

    for photo in photos:
        filename = photo["filename"]
        if (
            not filename
            or Path(filename).name != filename
            or not filename.startswith("inmueble_")
        ):
            continue
        try:
            with get_db() as db:
                reference_count = db.execute("""
                    SELECT
                        (SELECT COUNT(*) FROM vehicle_photos
                         WHERE filename = %s) +
                        (SELECT COUNT(*) FROM property_photos
                         WHERE filename = %s) AS count
                """, (filename, filename)).fetchone()["count"]
            if reference_count == 0:
                delete_photo_from_storage(filename)
        except Exception:
            app.logger.exception(
                "No se pudo eliminar la fotografía %s de Supabase Storage.",
                filename,
            )

    flash("El inmueble se eliminó correctamente.", "success")
    return redirect(url_for("property_catalog"))


@app.route("/vehiculo/<int:vehicle_id>/editar", methods=["GET", "POST"])
@login_required
def vehicle_edit(vehicle_id):
    user = current_user()

    if not user:
        abort(403)

    with get_db() as db:
        vehicle = db.execute(
            "SELECT * FROM vehicles WHERE id = %s",
            (vehicle_id,)
        ).fetchone()

    if not vehicle:
        abort(404)

    if user["role"] != "admin" and vehicle["user_id"] != user["id"]:
        abort(403)

    if request.method == "POST":
        verify_form_csrf()

        province = request.form.get("province", "").strip()
        neighborhood = request.form.get("neighborhood", "").strip()

        if province and province not in PROVINCES:
            flash("Selecciona una provincia valida.", "error")
            return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))

        location = (
            f"{province}, {neighborhood}" if neighborhood
            else province
        ) if province else vehicle["location"]

        required = [
            "category", "brand", "model", "year", "price",
            "contact_name", "whatsapp"
        ]

        missing = [
            field for field in required
            if not request.form.get(field, "").strip()
        ]

        if missing:
            flash("Completa todos los campos obligatorios.", "error")
            return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))

        try:
            year = int(request.form["year"])
            price = float(request.form["price"])
            kilometers = int(request.form.get("kilometers") or 0)

            if year < 1900 or year > 2100 or price <= 0 or kilometers < 0:
                raise ValueError

        except ValueError:
            flash("Revisa el año, el precio y los kilómetros.", "error")
            return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))

        fotografias = []

        for photo in request.files.getlist("photos"):
            if photo and photo.filename:
                original_name = photo.filename.replace("\\", "/").split("/")[-1]
                tipo_mime = validar_fotografia(photo, original_name)

                if not tipo_mime:
                    flash(
                        "Una fotografía no es válida. Usa imágenes JPG, PNG o WEBP.",
                        "error"
                    )
                    return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))

                fotografias.append((photo, original_name, tipo_mime))

        cover_value = request.form.get("cover_photo_id", "").strip()
        try:
            selected_cover_id = int(cover_value) if cover_value else None
            if selected_cover_id is not None and selected_cover_id <= 0:
                raise ValueError
        except ValueError:
            flash("La foto de portada seleccionada no es válida.", "error")
            return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))

        try:
            remove_ids = set()

            for value in request.form.getlist("remove_photo_ids"):
                try:
                    photo_id = int(value)
                except ValueError:
                    abort(400)

                if photo_id > 0:
                    remove_ids.add(photo_id)

            archivos_subidos = []
            archivos_eliminados = []

            accepts_trade = (
                1 if request.form.get("accepts_trade") == "on" else 0
            )

            # Los datos internos del titular solo pueden modificarse desde una sesión admin.
            if user["role"] == "admin":
                try:
                    owner_payout = parse_optional_amount(
                        request.form.get("owner_payout")
                    )
                except InvalidOperation:
                    flash("El valor a pagar al titular no es válido.", "error")
                    return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))
                owner_name = request.form.get("owner_name", "").strip() or None
                owner_phone = request.form.get("owner_phone", "").strip() or None
                owner_dni = request.form.get("owner_dni", "").strip() or None
            else:
                owner_payout = vehicle["owner_payout"]
                owner_name = vehicle["owner_name"]
                owner_phone = vehicle["owner_phone"]
                owner_dni = vehicle["owner_dni"]

            try:
                with get_db() as db:
                    if selected_cover_id is not None:
                        selected_photo = db.execute("""
                            SELECT id
                            FROM vehicle_photos
                            WHERE id = %s AND vehicle_id = %s
                        """, (selected_cover_id, vehicle_id)).fetchone()

                        if not selected_photo:
                            flash("La foto de portada no pertenece a esta publicación.", "error")
                            return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))

                        if selected_cover_id in remove_ids:
                            selected_cover_id = None

                    db.execute("""
                        UPDATE vehicles SET
                            category = %s,
                            brand = %s,
                            model = %s,
                            year = %s,
                            kilometers = %s,
                            price = %s,
                            owner_payout = %s,
                            owner_name = %s,
                            owner_phone = %s,
                            owner_dni = %s,
                            province = %s,
                            location = %s,
                            neighborhood = %s,
                            description = %s,
                            contact_name = %s,
                            whatsapp = %s,
                            email = %s,
                            accepts_trade = %s,
                            trade_details = %s
                        WHERE id = %s
                    """, (
                        request.form["category"].strip(),
                        request.form["brand"].strip(),
                        request.form["model"].strip(),
                        year,
                        kilometers,
                        price,
                        owner_payout,
                        owner_name,
                        owner_phone,
                        owner_dni,
                        province or vehicle["province"],
                        location,
                        neighborhood,
                        request.form.get("description", "").strip(),
                        request.form["contact_name"].strip(),
                        request.form["whatsapp"].strip(),
                        request.form.get("email", "").strip(),
                        accepts_trade,
                        request.form.get("trade_details", "").strip(),
                        vehicle_id
                    ))

                    for photo_id in remove_ids:
                        photo = db.execute("""
                            SELECT filename
                            FROM vehicle_photos
                            WHERE id = %s AND vehicle_id = %s
                        """, (photo_id, vehicle_id)).fetchone()

                        if photo:
                            db.execute(
                                "DELETE FROM vehicle_photos WHERE id = %s AND vehicle_id = %s",
                                (photo_id, vehicle_id)
                            )
                            archivos_eliminados.append(photo["filename"])

                    for photo, original_name, tipo_mime in fotografias:
                        extension = original_name.rsplit(".", 1)[1].lower()
                        filename = secure_filename(
                            f"{uuid4().hex}.{extension}"
                        )

                        archivos_subidos.append(filename)

                        upload_photo_to_storage(
                            photo, filename, tipo_mime
                        )

                        db.execute("""
                            INSERT INTO vehicle_photos
                                (vehicle_id, filename, is_cover)
                            VALUES (%s, %s, FALSE)
                        """, (vehicle_id, filename))

                    if selected_cover_id is not None:
                        db.execute("""
                            UPDATE vehicle_photos
                            SET is_cover = FALSE
                            WHERE vehicle_id = %s
                        """, (vehicle_id,))

                        db.execute("""
                            UPDATE vehicle_photos
                            SET is_cover = TRUE
                            WHERE id = %s AND vehicle_id = %s
                        """, (selected_cover_id, vehicle_id))
                    else:
                        portada_actual = db.execute("""
                            SELECT id
                            FROM vehicle_photos
                            WHERE vehicle_id = %s AND is_cover = TRUE
                            LIMIT 1
                        """, (vehicle_id,)).fetchone()

                        if not portada_actual:
                            primera_foto = db.execute("""
                                SELECT id
                                FROM vehicle_photos
                                WHERE vehicle_id = %s
                                ORDER BY id
                                LIMIT 1
                            """, (vehicle_id,)).fetchone()

                            if primera_foto:
                                db.execute("""
                                    UPDATE vehicle_photos
                                    SET is_cover = FALSE
                                    WHERE vehicle_id = %s
                                """, (vehicle_id,))

                                db.execute("""
                                    UPDATE vehicle_photos
                                    SET is_cover = TRUE
                                    WHERE id = %s AND vehicle_id = %s
                                """, (primera_foto["id"], vehicle_id))

            except Exception:
                for filename in archivos_subidos:
                    try:
                        delete_photo_from_storage(filename)
                    except Exception:
                        app.logger.exception(
                            "No se pudo limpiar la foto nueva %s.",
                            filename
                        )
                raise

            for filename in archivos_eliminados:
                if not filename or Path(filename).name != filename:
                    continue

                with get_db() as db:
                    references = db.execute("""
                        SELECT COUNT(*) AS count
                        FROM vehicle_photos
                        WHERE filename = %s
                    """, (filename,)).fetchone()["count"]

                if references == 0:
                    try:
                        delete_photo_from_storage(filename)
                    except Exception:
                        app.logger.exception(
                            "No se pudo eliminar la foto %s de Supabase.",
                            filename
                        )

        except Exception:
            app.logger.exception(
                "Error al editar el vehículo %s.",
                vehicle_id
            )
            flash(
                "No se pudo completar la edición. Intenta nuevamente.",
                "error"
            )
            return redirect(url_for("vehicle_edit", vehicle_id=vehicle_id))

        flash("Publicación actualizada correctamente.", "success")
        return redirect(url_for("vehicle_detail", vehicle_id=vehicle_id))

    with get_db() as db:
        photos = db.execute("""
            SELECT id, filename, is_cover
            FROM vehicle_photos
            WHERE vehicle_id = %s
            ORDER BY is_cover DESC, id
        """, (vehicle_id,)).fetchall()

    return render_template(
        "edit_vehicle.html",
        vehicle=vehicle,
        photos=photos,
        csrf_token=get_form_csrf_token(),
        provinces=PROVINCES,
        is_admin=(user["role"] == "admin")
    )

@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    if not filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
        abort(404)

    return redirect(get_public_photo_url(filename))


def solicitar_orden_mercadopago(datos, access_token, clave_idempotencia):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "X-Idempotency-Key": clave_idempotencia
    }
    id_orden_recibida = None
    resultado_ambiguo = False

    for intento in range(2):
        try:
            respuesta = requests.post(
                "https://api.mercadopago.com/v1/orders",
                headers=headers,
                json=datos,
                timeout=30
            )
        except requests.RequestException:
            resultado_ambiguo = True
            continue

        codigo = getattr(respuesta, "status_code", 0)
        if not respuesta.ok:
            es_transitorio = (
                codigo in {408, 409, 425, 429}
                or 300 <= codigo < 400
                or codigo >= 500
            )
            if es_transitorio or resultado_ambiguo:
                resultado_ambiguo = True
                continue
            return "rejected", None, None

        try:
            orden = respuesta.json()
        except (requests.RequestException, ValueError):
            resultado_ambiguo = True
            continue

        if not isinstance(orden, dict):
            resultado_ambiguo = True
            continue

        id_orden = orden.get("id")
        if id_orden:
            id_orden_recibida = str(id_orden)

        checkout_url = orden.get("checkout_url")
        if (
            id_orden_recibida
            and isinstance(checkout_url, str)
            and checkout_url.startswith("https://")
        ):
            return "created", id_orden_recibida, checkout_url

        resultado_ambiguo = True

    return "ambiguous", id_orden_recibida, None



@app.route("/vehiculo/<int:vehicle_id>/destacar", methods=["POST"])
@login_required
def vehicle_feature_payment(vehicle_id):
    user = current_user()

    token = session.get("feature_csrf_token")
    enviado = request.form.get("csrf_token", "")

    if not token or not secrets.compare_digest(token, enviado):
        abort(400)

    with get_db() as db:
        vehicle = db.execute(
            "SELECT * FROM vehicles WHERE id = %s AND status = 'published'",
            (vehicle_id,)
        ).fetchone()

    if vehicle is None:
        abort(404)

    if user["role"] != "admin" and vehicle["user_id"] != user["id"]:
        abort(403)

    planes = {
        7: 2000,
        15: 4000,
        30: 7000
    }

    try:
        dias = int(request.form.get("plan_days", ""))
    except (TypeError, ValueError):
        abort(400)

    if dias not in planes:
        abort(400)

    access_token = os.getenv("MERCADOPAGO_ACCESS_TOKEN")
    if not access_token:
        flash("Falta configurar el acceso a Mercado Pago.", "error")
        return redirect(url_for("vehicle_detail", vehicle_id=vehicle_id))

    importe = planes[dias]
    referencia = "automatch-" + uuid4().hex
    clave_idempotencia = str(uuid4())

    with get_db() as db:
        db.execute("""
            INSERT INTO payments (
                user_id, vehicle_id, beneficiary_user_id,
                initiated_by_admin, plan_days, amount,
                currency, payment_method, status,
                external_reference, idempotency_key
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, 'ARS',
                'mercadopago', 'pending', %s, %s
            )
        """, (
            user["id"], vehicle_id, vehicle["user_id"],
            user["role"] == "admin", dias, importe,
            referencia, clave_idempotencia
        ))

    datos = {
        "type": "online",
        "processing_mode": "manual",
        "capture_mode": "automatic",
        "total_amount": f"{importe:.2f}",
        "external_reference": referencia,
        "description": f"Destacado AUTOMATCH por {dias} días",
        "payer": {
            "email": user["email"]
        },
        "items": [{
            "title": f"Publicación destacada por {dias} días",
            "unit_price": f"{importe:.2f}",
            "quantity": 1
        }]
    }

    estado_orden, order_id, checkout_url = solicitar_orden_mercadopago(
        datos, access_token, clave_idempotencia
    )

    if estado_orden == "rejected":
        with get_db() as db:
            db.execute("""
                UPDATE payments
                SET status = 'error'
                WHERE external_reference = %s AND status = 'pending'
            """, (referencia,))

        app.logger.warning("Mercado Pago rechazo definitivamente la orden.")
        flash("Mercado Pago no pudo aceptar el inicio del pago.", "error")
        return redirect(url_for("vehicle_detail", vehicle_id=vehicle_id))

    if order_id:
        with get_db() as db:
            orden_actualizada = db.execute("""
                UPDATE payments
                SET mp_order_id = COALESCE(mp_order_id, %s),
                    checkout_url = COALESCE(%s, checkout_url)
                WHERE external_reference = %s
                  AND (mp_order_id IS NULL OR mp_order_id = %s)
            """, (order_id, checkout_url, referencia, order_id))

        if orden_actualizada.rowcount != 1:
            app.logger.error(
                "No se pudo asociar la orden creada al pago %s.",
                referencia
            )
            estado_orden = "ambiguous"

    if estado_orden == "ambiguous":
        app.logger.warning(
            "El inicio del pago quedo pendiente de confirmacion para %s.",
            referencia
        )
        flash(
            "El pago quedo pendiente de confirmacion. No inicies otro intento "
            "hasta verificar el estado de esta operacion.",
            "error"
        )
        return redirect(url_for("vehicle_detail", vehicle_id=vehicle_id))

    return redirect(checkout_url)



def verificar_firma_mercadopago(data_id):
    secreto = os.getenv("MERCADOPAGO_WEBHOOK_SECRET")
    firma = request.headers.get("x-signature", "")
    request_id = request.headers.get("x-request-id", "")

    if (
        not secreto
        or not firma
        or not request_id.strip()
        or not data_id
    ):
        return False

    partes = {}
    for elemento in firma.split(","):
        if "=" not in elemento:
            return False
        clave, valor = elemento.split("=", 1)
        clave = clave.strip()
        valor = valor.strip()
        if not clave or not valor or clave in partes:
            return False
        partes[clave] = valor

    timestamp = partes.get("ts")
    firma_recibida = partes.get("v1")

    if (
        not timestamp
        or not timestamp.isascii()
        or not timestamp.isdigit()
        or not firma_recibida
        or len(firma_recibida) != hashlib.sha256().digest_size * 2
        or any(
            caracter not in "0123456789abcdefABCDEF"
            for caracter in firma_recibida
        )
    ):
        return False

    manifest = (
        f"id:{data_id};"
        f"request-id:{request_id};"
        f"ts:{timestamp};"
    )

    firma_calculada = hmac.new(
        secreto.encode("utf-8"),
        manifest.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(firma_calculada, firma_recibida)


@app.route("/webhook/mercadopago", methods=["POST"])
def mercado_pago_webhook():
    secreto = os.getenv("MERCADOPAGO_WEBHOOK_SECRET")
    access_token = os.getenv("MERCADOPAGO_ACCESS_TOKEN")

    if not secreto or not access_token:
        app.logger.error("Falta configurar el secreto o Access Token de Mercado Pago.")
        return "", 503

    notificacion = request.get_json(silent=True)
    if not isinstance(notificacion, dict):
        return "", 400

    datos_notificacion = notificacion.get("data")
    if not isinstance(datos_notificacion, dict):
        return "", 400

    data_id = request.args.get("data.id")
    body_id = datos_notificacion.get("id")

    if not data_id or str(body_id) != str(data_id):
        return "", 400

    if not verificar_firma_mercadopago(data_id):
        app.logger.warning("Firma de webhook inválida.")
        return "", 401

    if notificacion.get("type") != "order":
        return "", 200

    live_mode = notificacion.get("live_mode")
    if not isinstance(live_mode, bool) or live_mode != is_production:
        app.logger.warning(
            "Se ignoró una notificación de Mercado Pago incompatible con AUTOMATCH_ENV."
        )
        return "", 200

    try:
        respuesta = requests.get(
            f"https://api.mercadopago.com/v1/orders/{data_id}",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=(3, 8)
        )
        if not respuesta.ok:
            app.logger.error(
                "No se pudo consultar la orden notificada (HTTP %s).",
                respuesta.status_code,
            )
            return "", 503

        orden = respuesta.json()

        if not isinstance(orden, dict):
            app.logger.error(
                "La respuesta de la orden no tiene un formato válido."
            )
            return "", 503

        if str(orden.get("id")) != str(data_id):
            return "", 200

        if (
            orden.get("status") != "processed"
            or orden.get("status_detail") != "accredited"
        ):
            return "", 200

        monedas_por_sitio = {"MLA": "ARS"}
        moneda = monedas_por_sitio.get(orden.get("country_code"))
        if moneda is None:
            app.logger.warning("La orden proviene de un sitio no admitido.")
            return "", 200

        referencia = orden.get("external_reference")
        importe_orden = Decimal(str(orden.get("total_amount")))
        importe_pagado = Decimal(str(orden.get("total_paid_amount")))

        datos_transacciones = orden.get("transactions")
        pagos_transaccion = (
            datos_transacciones.get("payments")
            if isinstance(datos_transacciones, dict)
            else None
        )
        if not isinstance(pagos_transaccion, list) or not pagos_transaccion:
            app.logger.warning("La orden no contiene pagos para validar.")
            return "", 200

        importes_transaccion = []
        importes_acreditados = []
        for pago_transaccion in pagos_transaccion:
            if not isinstance(pago_transaccion, dict):
                app.logger.warning("La orden contiene un pago invalido.")
                return "", 200

            if (
                pago_transaccion.get("status") != "processed"
                or pago_transaccion.get("status_detail") != "accredited"
            ):
                return "", 200

            importe_transaccion = Decimal(
                str(pago_transaccion.get("amount"))
            )
            importe_acreditado = Decimal(
                str(pago_transaccion.get("paid_amount"))
            )
            if (
                importe_transaccion <= 0
                or importe_acreditado != importe_transaccion
            ):
                app.logger.warning(
                    "El importe acreditado de una transaccion no coincide."
                )
                return "", 200

            importes_transaccion.append(importe_transaccion)
            importes_acreditados.append(importe_acreditado)

        importe_total_transacciones = sum(
            importes_transaccion, Decimal("0")
        )
        importe_total_acreditado = sum(
            importes_acreditados, Decimal("0")
        )

    except (
        requests.RequestException,
        ValueError,
        InvalidOperation,
        TypeError,
    ) as error:
        app.logger.error(
            "Error al verificar la orden de Mercado Pago (%s).",
            type(error).__name__,
        )
        return "", 503

    planes = {
        7: Decimal("2000"),
        15: Decimal("4000"),
        30: Decimal("7000")
    }

    try:
        with get_db() as db:
            pagos = db.execute("""
                SELECT id, vehicle_id, user_id, beneficiary_user_id,
                       initiated_by_admin, plan_days, amount, currency,
                       status, external_reference, mp_order_id
                FROM payments
                WHERE external_reference = %s
                  AND (mp_order_id = %s OR mp_order_id IS NULL)
                FOR UPDATE
            """, (referencia, str(data_id))).fetchall()

            if len(pagos) > 1:
                app.logger.error(
                    "Referencia externa duplicada; no se aplicó la orden."
                )
                abort(503)

            if not pagos:
                app.logger.warning(
                    "Orden sin pago asociado en AUTOMATCH."
                )
                return "", 200

            pago = pagos[0]

            if pago["status"] != "pending":
                return "", 200

            dias = pago["plan_days"]

            if (
                dias not in planes
                or Decimal(str(pago["amount"])) != planes[dias]
                or importe_orden != planes[dias]
                or importe_pagado != planes[dias]
                or importe_total_transacciones != planes[dias]
                or importe_total_acreditado != planes[dias]
                or moneda != "ARS"
                or pago["currency"] != "ARS"
            ):
                app.logger.warning(
                    "Importe o moneda no coinciden con el pago."
                )
                return "", 200

            vehiculo = db.execute("""
                SELECT id, user_id
                FROM vehicles
                WHERE id = %s AND status = 'published'
                FOR UPDATE
            """, (pago["vehicle_id"],)).fetchone()

            if not vehiculo:
                app.logger.error(
                    "Pago acreditado, pero el vehículo no existe o no está "
                    "publicado."
                )
                return "", 200

            beneficiario_id = pago["beneficiary_user_id"]
            if beneficiario_id is None:
                es_pago_legacy_del_propietario = (
                    pago["initiated_by_admin"] is not True
                    and pago["user_id"] == vehiculo["user_id"]
                )
                if not es_pago_legacy_del_propietario:
                    app.logger.warning(
                        "El pago no tiene un beneficiario verificable."
                    )
                    return "", 200
                app.logger.warning(
                    "Pago anterior a la migración; se verificó al propietario."
                )
            elif beneficiario_id != vehiculo["user_id"]:
                app.logger.warning(
                    "El beneficiario del pago no coincide con el propietario."
                )
                return "", 200

            vehiculo_actualizado = db.execute("""
                UPDATE vehicles
                SET featured = 1,
                    featured_until =
                        GREATEST(
                            COALESCE(featured_until, CURRENT_TIMESTAMP),
                            CURRENT_TIMESTAMP
                        ) + (%s * INTERVAL '1 day')
                WHERE id = %s AND status = 'published'
                RETURNING featured, featured_until
            """, (dias, pago["vehicle_id"])).fetchone()

            if (
                not vehiculo_actualizado
                or not vehiculo_actualizado["featured"]
            ):
                app.logger.error(
                    "No se pudo activar el destacado del vehículo."
                )
                return "", 200

            vencimiento = vehiculo_actualizado["featured_until"]

            pago_actualizado = db.execute("""
                UPDATE payments
                SET mp_order_id = COALESCE(mp_order_id, %s),
                    status = 'approved',
                    approved_at = CURRENT_TIMESTAMP,
                    expires_at = %s
                WHERE id = %s AND status = 'pending'
                  AND (mp_order_id IS NULL OR mp_order_id = %s)
            """, (str(data_id), vencimiento, pago["id"], str(data_id)))

            if pago_actualizado.rowcount != 1:
                app.logger.error(
                    "No se pudo asociar la orden verificada al pago."
                )
                abort(503)
    except (psycopg.OperationalError, psycopg.InterfaceError) as error:
        app.logger.error(
            "Fallo temporal de base de datos al procesar el webhook (%s).",
            type(error).__name__,
        )
        return "", 503

    app.logger.info("Orden de Mercado Pago verificada.")
    return "", 200


@app.route("/vehiculo/<int:vehicle_id>")
def vehicle_detail(vehicle_id):
    with get_db() as db:
        vehicle = db.execute(
            "SELECT * FROM vehicles WHERE id = %s AND status = 'published'",
            (vehicle_id,)
        ).fetchone()
        if vehicle is None:
            abort(404)

        is_favorite = db.execute(
            "SELECT 1 FROM favorites WHERE user_id = %s AND vehicle_id = %s",
            (session.get("user_id"), vehicle_id)
        ).fetchone() is not None

        photos = db.execute(
            """SELECT filename FROM vehicle_photos
               WHERE vehicle_id = %s
               ORDER BY is_cover DESC, id""",
            (vehicle_id,)
        ).fetchall()
    if not session.get("feature_csrf_token"):
        session["feature_csrf_token"] = secrets.token_urlsafe(32)

    return render_template(
        "vehicle.html",
        vehicle=vehicle,
        photos=photos,
        is_favorite=is_favorite,
        feature_csrf_token=session["feature_csrf_token"],
        csrf_token=get_form_csrf_token()
    )


def obtener_vehiculo_para_marketplace(vehicle_id):
    user = current_user()
    if not user:
        abort(403)

    with get_db() as db:
        vehicle = db.execute(
            "SELECT * FROM vehicles WHERE id = %s AND status = 'published'",
            (vehicle_id,)
        ).fetchone()
        if vehicle is None:
            abort(404)

        if user["role"] != "admin" and vehicle["user_id"] != user["id"]:
            abort(403)

        photos = db.execute(
            """SELECT filename FROM vehicle_photos
               WHERE vehicle_id = %s
               ORDER BY is_cover DESC, id""",
            (vehicle_id,)
        ).fetchall()

    return vehicle, photos


@app.route("/vehiculo/<int:vehicle_id>/preparar-facebook-marketplace")
@login_required
def preparar_facebook_marketplace(vehicle_id):
    vehicle, photos = obtener_vehiculo_para_marketplace(vehicle_id)
    ubicacion = (
        f"{vehicle['province']}, {vehicle['neighborhood']}"
        if vehicle.get("province") and vehicle.get("neighborhood")
        else vehicle.get("province") or vehicle.get("location") or ""
    )
    descripcion = vehicle.get("description") or "Sin descripción."
    texto_publicacion = "\n".join((
        f"Marca y modelo: {vehicle['brand']} {vehicle['model']}",
        f"Año: {vehicle['year']}",
        f"Precio: ${precio_es(vehicle['price'])}",
        f"Ubicación: {ubicacion}",
        f"Descripción: {descripcion}",
    ))

    return render_template(
        "prepare_facebook_marketplace.html",
        vehicle=vehicle,
        photos=photos,
        ubicacion=ubicacion,
        texto_publicacion=texto_publicacion,
        facebook_marketplace_url=(
            "https://www.facebook.com/marketplace/create/vehicle"
        ),
    )


@app.route(
    "/vehiculo/<int:vehicle_id>/preparar-facebook-marketplace/fotos.zip"
)
@login_required
def descargar_fotos_facebook_marketplace(vehicle_id):
    _vehicle, photos = obtener_vehiculo_para_marketplace(vehicle_id)
    if not photos:
        abort(404)

    archivo_zip = BytesIO()
    with zipfile.ZipFile(
        archivo_zip,
        mode="w",
        compression=zipfile.ZIP_STORED,
    ) as archive:
        for index, photo in enumerate(photos, start=1):
            try:
                response = requests.get(
                    get_public_photo_url(photo["filename"]),
                    timeout=(3, 8),
                )
                response.raise_for_status()
            except requests.RequestException as error:
                app.logger.error(
                    "No se pudo obtener una fotografia de Supabase Storage "
                    "para preparar el ZIP (%s).",
                    type(error).__name__,
                )
                abort(502)

            nombre_archivo = (
                secure_filename(photo["filename"]) or f"fotografia-{index}"
            )
            archive.writestr(nombre_archivo, response.content)

    archivo_zip.seek(0)
    return send_file(
        archivo_zip,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"automatch-vehiculo-{vehicle_id}-fotos.zip",
    )


@app.route("/vehiculo/<int:vehicle_id>/eliminar", methods=["POST"])
@login_required
def vehicle_delete(vehicle_id):
    verify_form_csrf()
    user = current_user()

    if not user:
        abort(403)

    with get_db() as db:
        vehicle = db.execute(
            "SELECT id, user_id FROM vehicles WHERE id = %s",
            (vehicle_id,)
        ).fetchone()

        if vehicle is None:
            abort(404)

        if user["role"] != "admin" and vehicle["user_id"] != user["id"]:
            abort(403)

        photos = db.execute(
            "SELECT filename FROM vehicle_photos WHERE vehicle_id = %s",
            (vehicle_id,)
        ).fetchall()

        filenames = [photo["filename"] for photo in photos]

        db.execute(
            "DELETE FROM vehicle_photos WHERE vehicle_id = %s",
            (vehicle_id,)
        )

        db.execute(
            "DELETE FROM vehicles WHERE id = %s",
            (vehicle_id,)
        )

    # Eliminar archivos solamente si ningun otro vehiculo los utiliza.
    for filename in filenames:
        if not filename or Path(filename).name != filename:
            continue

        with get_db() as db:
            references = db.execute(
                "SELECT COUNT(*) AS count FROM vehicle_photos WHERE filename = %s",
                (filename,)
            ).fetchone()["count"]

        if references == 0:
            try:
                get_s3_client().delete_object(
                    Bucket=os.environ["SUPABASE_STORAGE_BUCKET"],
                    Key=filename
                )
            except Exception:
                app.logger.exception(
                    "No se pudo eliminar la foto %s de Supabase Storage",
                    filename
                )

    flash("La publicacion fue eliminada correctamente.", "success")
    return redirect(url_for("index"))


@app.errorhandler(413)
def too_large(_error):
    if request.endpoint in {"property_publish", "property_edit"}:
        flash(
            "Las fotografías superan el límite permitido de 32 MB por envío.",
            "error",
        )
        return redirect(request.path)
    flash("La solicitud supera el límite permitido de 8 MB.", "error")
    return redirect(url_for("publish"))





def verificar_admin():
    user = current_user()
    if not user or user["role"] != "admin":
        abort(403)

    token = session.get("admin_csrf_token")
    enviado = request.form.get("csrf_token", "")

    if not token or not secrets.compare_digest(token, enviado):
        abort(400)


@app.route("/admin")
@login_required
def admin_dashboard():
    verificar_usuario = current_user()

    if not verificar_usuario or verificar_usuario["role"] != "admin":
        abort(403)

    registrar_visita()

    if not session.get("admin_csrf_token"):
        session["admin_csrf_token"] = secrets.token_urlsafe(32)

    with get_db() as db:
        total_users = db.execute(
            "SELECT COUNT(*) AS count FROM users"
        ).fetchone()["count"]

        total_vehicles = db.execute(
            "SELECT COUNT(*) AS count FROM vehicles"
        ).fetchone()["count"]

        published_vehicles = db.execute(
            "SELECT COUNT(*) AS count FROM vehicles WHERE status = 'published'"
        ).fetchone()["count"]

        featured_vehicles = db.execute(
            "SELECT COUNT(*) AS count FROM vehicles WHERE featured = 1"
        ).fetchone()["count"]
        total_visits = db.execute(
            "SELECT COUNT(*) AS count FROM site_visits"
        ).fetchone()["count"]

        today_visits = db.execute("""
            SELECT COUNT(*) AS count
            FROM site_visits
            WHERE (visited_at AT TIME ZONE 'America/Argentina/Cordoba')::date =
                  (CURRENT_TIMESTAMP AT TIME ZONE 'America/Argentina/Cordoba')::date
        """).fetchone()["count"]

        last_7_days_visits = db.execute("""
            SELECT COUNT(*) AS count
            FROM site_visits
            WHERE (visited_at AT TIME ZONE 'America/Argentina/Cordoba')::date >=
                  (CURRENT_TIMESTAMP AT TIME ZONE 'America/Argentina/Cordoba')::date - 6
        """).fetchone()["count"]

        visits_by_day = db.execute("""
            SELECT
                (visited_at AT TIME ZONE 'America/Argentina/Cordoba')::date AS day,
                COUNT(*) AS visits
            FROM site_visits
            WHERE (visited_at AT TIME ZONE 'America/Argentina/Cordoba')::date >=
                  (CURRENT_TIMESTAMP AT TIME ZONE 'America/Argentina/Cordoba')::date - 6
            GROUP BY day
            ORDER BY day DESC
        """).fetchall()

        users = db.execute("""
            SELECT id, name, email, phone, created_at
            FROM users
            ORDER BY id DESC
            LIMIT 100
        """).fetchall()

        vehicles = db.execute("""
            SELECT
                v.id, v.brand, v.model, v.year, v.price,
                v.location, v.status, v.featured, v.created_at,
                u.name AS owner_name,
                u.phone AS owner_phone,
                (
                    SELECT filename
                    FROM vehicle_photos p
                    WHERE p.vehicle_id = v.id
                    ORDER BY p.is_cover DESC, p.id
                    LIMIT 1
                ) AS photo
            FROM vehicles v
            LEFT JOIN users u ON u.id = v.user_id
            ORDER BY v.id DESC
            LIMIT 100
        """).fetchall()

    return render_template(
        "admin.html",
        total_users=total_users,
        total_vehicles=total_vehicles,
        published_vehicles=published_vehicles,
        featured_vehicles=featured_vehicles,
        total_visits=total_visits,
        today_visits=today_visits,
        last_7_days_visits=last_7_days_visits,
        visits_by_day=visits_by_day,
        users=users,
        vehicles=vehicles,
        csrf_token=session["admin_csrf_token"]
    )



@app.route("/admin/vehiculo/<int:vehicle_id>/editar", methods=["GET", "POST"])
@login_required
def admin_vehicle_edit(vehicle_id):
    user = current_user()
    if not user or user["role"] != "admin":
        abort(403)

    if request.method == "POST":
        verificar_admin()

        raw_plate = request.form.get("plate", "").strip()
        plate = normalize_vehicle_plate(raw_plate) if raw_plate else None
        if raw_plate and plate is None:
            flash("La patente debe tener entre 5 y 8 letras o números.", "error")
            return redirect(url_for("admin_vehicle_edit", vehicle_id=vehicle_id))
        try:
            owner_payout = parse_optional_amount(request.form.get("owner_payout"))
        except InvalidOperation:
            flash("El valor a pagar al titular no es válido.", "error")
            return redirect(url_for("admin_vehicle_edit", vehicle_id=vehicle_id))
        owner_name = request.form.get("owner_name", "").strip() or None
        owner_phone = request.form.get("owner_phone", "").strip() or None
        owner_dni = request.form.get("owner_dni", "").strip() or None

        province = request.form.get("province", "").strip()
        neighborhood = request.form.get("neighborhood", "").strip()

        if province and province not in PROVINCES:
            flash("Selecciona una provincia valida.", "error")
            return redirect(url_for("admin_vehicle_edit", vehicle_id=vehicle_id))

        required = [
            "category", "brand", "model", "year", "price",
            "contact_name", "whatsapp"
        ]

        missing = [
            field for field in required
            if not request.form.get(field, "").strip()
        ]

        if missing:
            flash("CompletÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡ todos los campos obligatorios.", "error")
            return redirect(url_for("admin_vehicle_edit", vehicle_id=vehicle_id))

        try:
            year = int(request.form["year"])
            price = float(request.form["price"])
            kilometers = int(request.form.get("kilometers") or 0)

            if year < 1900 or year > 2100 or price <= 0 or kilometers < 0:
                raise ValueError
        except ValueError:
            flash("RevisÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â¡ el aÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â±o, el precio y los kilÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³metros.", "error")
            return redirect(url_for("admin_vehicle_edit", vehicle_id=vehicle_id))

        accepts_trade = 1 if request.form.get("accepts_trade") == "on" else 0

        with get_db() as db:
            ensure_vehicles_plate_column(db)
            vehicle = db.execute(
                "SELECT province, location FROM vehicles WHERE id = %s",
                (vehicle_id,)
            ).fetchone()

            if not vehicle:
                abort(404)

            location = (
                f"{province}, {neighborhood}" if neighborhood
                else province
            ) if province else vehicle["location"]

            province_to_save = province or vehicle["province"]

            result = db.execute("""
                UPDATE vehicles SET
                    category = %s,
                    brand = %s,
                    model = %s,
                    plate = %s,
                    owner_payout = %s,
                    owner_name = %s,
                    owner_phone = %s,
                    owner_dni = %s,
                    year = %s,
                    kilometers = %s,
                    price = %s,
                    province = %s,
                    location = %s,
                    neighborhood = %s,
                    description = %s,
                    contact_name = %s,
                    whatsapp = %s,
                    email = %s,
                    accepts_trade = %s,
                    trade_details = %s
                WHERE id = %s
            """, (
                request.form["category"].strip(),
                request.form["brand"].strip(),
                request.form["model"].strip(),
                plate,
                owner_payout,
                owner_name,
                owner_phone,
                owner_dni,
                year,
                kilometers,
                price,
                province_to_save,
                location,
                neighborhood,
                request.form.get("description", "").strip(),
                request.form["contact_name"].strip(),
                request.form["whatsapp"].strip(),
                request.form.get("email", "").strip(),
                accepts_trade,
                request.form.get("trade_details", "").strip(),
                vehicle_id
            ))

            if result.rowcount == 0:
                abort(404)

        flash("VehÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â­culo actualizado correctamente.", "success")
        return redirect(url_for("admin_dashboard"))

    if not session.get("admin_csrf_token"):
        session["admin_csrf_token"] = secrets.token_urlsafe(32)

    with get_db() as db:
        ensure_vehicles_plate_column(db)
        vehicle = db.execute(
            "SELECT * FROM vehicles WHERE id = %s",
            (vehicle_id,)
        ).fetchone()

    if not vehicle:
        abort(404)

    return render_template(
        "admin_edit_vehicle.html",
        vehicle=vehicle,
        csrf_token=session["admin_csrf_token"],
        provinces=PROVINCES
    )


@app.route("/admin/vehiculo/<int:vehicle_id>/estado", methods=["POST"])
@login_required
def admin_vehicle_status(vehicle_id):
    verificar_admin()

    new_status = request.form.get("status")

    if new_status not in ("published", "suspended"):
        abort(400)

    with get_db() as db:
        result = db.execute(
            "UPDATE vehicles SET status = %s WHERE id = %s",
            (new_status, vehicle_id)
        )

        if result.rowcount == 0:
            abort(404)

    if new_status == "published":
        flash("La publicaciÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³n fue reactivada.", "success")
    else:
        flash("La publicaciÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â³n fue suspendida.", "success")

    return redirect(url_for("admin_dashboard"))


@app.route("/admin/vehiculo/<int:vehicle_id>/eliminar", methods=["POST"])
@login_required
def admin_vehicle_delete(vehicle_id):
    verificar_admin()

    with get_db() as db:
        vehicle = db.execute(
            "SELECT id FROM vehicles WHERE id = %s",
            (vehicle_id,)
        ).fetchone()

        if not vehicle:
            abort(404)

        photos = db.execute(
            "SELECT filename FROM vehicle_photos WHERE vehicle_id = %s",
            (vehicle_id,)
        ).fetchall()

        filenames = [photo["filename"] for photo in photos]

        db.execute(
            "DELETE FROM vehicle_photos WHERE vehicle_id = %s",
            (vehicle_id,)
        )

        db.execute(
            "DELETE FROM vehicles WHERE id = %s",
            (vehicle_id,)
        )

    # Los archivos se eliminan solamente despues de borrar los registros.
    for filename in filenames:
        if not filename or Path(filename).name != filename:
            continue

        with get_db() as db:
            references = db.execute(
                "SELECT COUNT(*) AS count FROM vehicle_photos WHERE filename = %s",
                (filename,)
            ).fetchone()["count"]

        if references == 0:
            try:
                get_s3_client().delete_object(
                    Bucket=os.environ["SUPABASE_STORAGE_BUCKET"],
                    Key=filename
                )
            except Exception:
                app.logger.exception(
                    "No se pudo eliminar la foto %s de Supabase Storage",
                    filename
                )

    flash("El vehÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â­culo y sus fotografÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â­as fueron eliminados.", "success")
    return redirect(url_for("admin_dashboard"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
