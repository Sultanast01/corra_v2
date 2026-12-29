"""Entry point for hosting (PythonAnywhere, Render, gunicorn) and for `python wsgi.py` locally."""
from corra import create_app

app = create_app()

if __name__ == "__main__":
    app.run(debug=False, port=5000)
