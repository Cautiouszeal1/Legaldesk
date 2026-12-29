"""Local start: python run.py  ->  http://127.0.0.1:5000"""
import os

from legaldesk import create_app, setup_needed

missing = setup_needed()
app = setup_needed.page(missing) if missing else create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, threaded=True)
