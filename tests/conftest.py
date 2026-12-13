"""A throwaway database and fake keys, set before the app is imported."""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp()
os.environ.update(DATABASE_URL=f"sqlite:///{TMP}/test.db", UPLOAD_DIR=f"{TMP}/uploads", FAL_KEY="test",
                  REVENUECAT_SECRET_KEY="test", S3_BUCKET_NAME="", OPENAI_API_KEY="test", ELEVENLABS_API_KEY="test",
                  DEVICECHECK_KEY_ID="")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
