-- Add Google OAuth support to users
ALTER TABLE users
ADD COLUMN IF NOT EXISTS google_id VARCHAR(255);

-- Make Google ID unique
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'uq_users_google_id'
    ) THEN
        ALTER TABLE users
        ADD CONSTRAINT uq_users_google_id UNIQUE (google_id);
    END IF;
END $$;

-- Google-only users do not have a local password
ALTER TABLE users
ALTER COLUMN hashed_password DROP NOT NULL;


-- Password reset tokens
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    token_hash VARCHAR(64) NOT NULL UNIQUE,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    used BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT fk_password_reset_user
        FOREIGN KEY (user_id)
        REFERENCES users(id)
);

-- Index for user lookup
CREATE INDEX IF NOT EXISTS ix_password_reset_tokens_user_id
ON password_reset_tokens(user_id);