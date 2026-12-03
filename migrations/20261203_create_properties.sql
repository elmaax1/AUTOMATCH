BEGIN;

CREATE TABLE IF NOT EXISTS public.properties (
    id BIGSERIAL PRIMARY KEY,
    seed_key TEXT UNIQUE,
    user_id BIGINT REFERENCES public.users(id) ON DELETE SET NULL,
    property_type TEXT NOT NULL CHECK (
        property_type IN (
            'Casa', 'Departamento', 'Terreno', 'Cabaña',
            'Quinta', 'Campo', 'Local comercial', 'Otro'
        )
    ),
    operation TEXT NOT NULL CHECK (operation IN ('Venta', 'Alquiler')),
    title VARCHAR(180) NOT NULL,
    price NUMERIC(14, 2) NOT NULL CHECK (price > 0),
    currency CHAR(3) NOT NULL CHECK (currency IN ('ARS', 'USD')),
    province VARCHAR(100) NOT NULL,
    locality VARCHAR(120) NOT NULL,
    neighborhood VARCHAR(120),
    address_reference VARCHAR(300),
    land_surface NUMERIC(12, 2) CHECK (land_surface > 0),
    covered_surface NUMERIC(12, 2) CHECK (covered_surface > 0),
    land_dimensions VARCHAR(120),
    bedrooms SMALLINT CHECK (bedrooms BETWEEN 0 AND 99),
    bathrooms SMALLINT CHECK (bathrooms BETWEEN 0 AND 99),
    rooms SMALLINT CHECK (rooms BETWEEN 0 AND 99),
    garage BOOLEAN,
    property_state VARCHAR(80),
    services TEXT[] NOT NULL DEFAULT '{}',
    service_details TEXT,
    documents TEXT[] NOT NULL DEFAULT '{}',
    document_details TEXT,
    description TEXT NOT NULL,
    contact_name VARCHAR(120),
    contact_phone VARCHAR(40),
    contact_email VARCHAR(180),
    status TEXT NOT NULL DEFAULT 'published'
        CHECK (status IN ('published', 'suspended')),
    is_seed_listing BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS public.property_photos (
    id BIGSERIAL PRIMARY KEY,
    property_id BIGINT NOT NULL
        REFERENCES public.properties(id) ON DELETE CASCADE,
    filename VARCHAR(180) NOT NULL UNIQUE,
    is_cover BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS properties_catalog_idx
    ON public.properties (status, created_at DESC);

CREATE INDEX IF NOT EXISTS properties_location_idx
    ON public.properties (province, locality);

CREATE INDEX IF NOT EXISTS property_photos_property_idx
    ON public.property_photos (property_id, is_cover DESC, id);

CREATE UNIQUE INDEX IF NOT EXISTS property_photos_single_cover_idx
    ON public.property_photos (property_id)
    WHERE is_cover = TRUE;

INSERT INTO public.properties (
    seed_key, property_type, operation, title, price, currency,
    province, locality, address_reference, land_surface,
    land_dimensions, bedrooms, bathrooms, property_state, services,
    service_details, documents, document_details, description,
    status, is_seed_listing
)
VALUES (
    'anisacate-casa-terreno-v1', 'Casa', 'Venta',
    'CASA CON TERRENO – ANISACATE, CÓRDOBA', 30000000, 'ARS',
    'Córdoba', 'Anisacate',
    'Sobre Ruta Provincial 5, aproximadamente 500 metros después del cartel de bienvenida a Anisacate, mano derecha en dirección a Anisacate.',
    650, '13 x 50 metros', 2, 1, 'Obra gris',
    ARRAY['Agua', 'Electricidad', 'Gas', 'Cloacas'],
    'Instalaciones eléctricas, de agua y de gas realizadas; instalación de desagüe cloacal realizada. El agua se encuentra a 300 metros. Aberturas de aluminio con vidrios. Rejas en puertas y ventanas. Terreno cercado con alambre romboidal. Tranquera. Luz en la puerta.',
    ARRAY['Derechos posesorios', 'Planos', 'Otra documentación'],
    'La venta se realiza mediante cesión de derechos posesorios. Planos y documentación de construcción disponibles.',
    'Vivienda de 2 dormitorios, cocina, comedor y 1 baño, en obra gris, sobre un terreno de 650 m². La venta se realiza mediante cesión de derechos posesorios.',
    'published', TRUE
)
ON CONFLICT (seed_key) DO NOTHING;

COMMIT;
