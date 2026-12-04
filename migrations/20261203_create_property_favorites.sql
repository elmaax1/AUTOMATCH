BEGIN;

CREATE TABLE IF NOT EXISTS public.property_favorites (
    user_id BIGINT NOT NULL
        REFERENCES public.users(id) ON DELETE CASCADE,
    property_id BIGINT NOT NULL
        REFERENCES public.properties(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, property_id)
);

CREATE INDEX IF NOT EXISTS property_favorites_user_created_idx
    ON public.property_favorites (user_id, created_at DESC);

COMMIT;
