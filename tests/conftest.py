"""Test configuration. Settings are validated at import, so safe test values are
set BEFORE any app module is imported."""

import os

_TEST_ENV = {
    "APP_ENV": "test",
    "DATABASE_URL": "postgresql+asyncpg://vocai:vocai_dev_password@localhost:5432/vocai_test",
    "REDIS_URL": "redis://localhost:6379/15",
    "JWT_SECRET_KEY": "a" * 64,
    "JWT_REFRESH_SECRET_KEY": "b" * 64,
    "SUPER_ADMIN_JWT_SECRET": "c" * 64,
    "OTP_HMAC_SECRET": "d" * 64,
    "FERNET_KEY": "6Qdp5vmRk5yJ4oZ0y0B8w7cTq3o9j5k6w9n1b2v3c4E=",
    "EMAIL_BACKEND": "console",
    "BCRYPT_ROUNDS": "10",
}
for key, value in _TEST_ENV.items():
    os.environ[key] = value
