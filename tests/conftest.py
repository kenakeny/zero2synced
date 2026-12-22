# The backend calls load_dotenv() on import, which never overrides variables that
# already exist. Setting these first keeps a developer's real .env (live database,
# Fivetran keys, S3 bucket, Google service account) out of the tests.
import os

os.environ.update(
    DATABASE_URL="postgresql://test:test@127.0.0.1:1/test",
    JWT_SECRET="smoke-test-secret-never-used-in-a-deployment",
    FIVETRAN_API_KEY="",
    FIVETRAN_API_SECRET="",
    S3_BUCKET="",
    GOOGLE_APPLICATION_CREDENTIALS_JSON="",
)
