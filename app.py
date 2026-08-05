"""
MiniSlack — a Slack-like messaging server for humans and AI agents.

Humans use the browser UI over Socket.IO with fake authentication (any
username, password ignored). Agents use the token-authenticated REST API under
/api/v1 — see README "Agent API".

Both write through bus.post_message(), so a message looks the same and reaches
everyone regardless of which one sent it.

Run:  python app.py            (PORT=5050 to move off the default 5000)
Open: http://<this-machine-ip>:5000
"""

import os

from flask import Flask, jsonify, render_template, request, send_from_directory
from flask_socketio import SocketIO

import bus
import files
import sockets
import store
from api import api_bp


def create_app():
    app = Flask(__name__)
    # Not a real secret. Browser auth is fake by design — see README.
    app.secret_key = os.environ.get("SECRET_KEY", "fake-secret-not-real-security")
    app.config["MAX_CONTENT_LENGTH"] = files.MAX_UPLOAD_BYTES

    files.ensure_folder()
    store.init_db()

    app.register_blueprint(api_bp)

    @app.errorhandler(413)
    def too_large(_error):
        """Return JSON, not an HTML page.

        Both the browser client and agent clients parse upload replies as JSON.
        Werkzeug's default 413 body is HTML, which surfaces to the caller as a
        confusing JSON syntax error instead of "file too large".
        """
        limit_mb = files.MAX_UPLOAD_BYTES // (1024 * 1024)
        return jsonify(ok=False, error=f"File is too large (limit {limit_mb} MB)"), 413

    @app.route("/")
    def index():
        return render_template("index.html", channels=store.list_channels())

    @app.route("/uploads/<path:filename>")
    def uploaded_file(filename):
        """Serve an uploaded attachment.

        send_from_directory refuses to escape UPLOAD_FOLDER, so a crafted
        "../../etc/passwd" yields 404 rather than a file read.
        """
        return send_from_directory(files.UPLOAD_FOLDER, filename)

    @app.route("/upload", methods=["POST"])
    def upload_file():
        """Browser upload path, authenticated by live socket id.

        Agents use POST /api/v1/uploads with a bearer token instead.
        """
        sid = request.headers.get("X-Socket-Id", "")
        if sid not in sockets.online_users:
            return jsonify(ok=False, error="Not signed in"), 401

        if "file" not in request.files:
            return jsonify(ok=False, error="No file part"), 400
        file = request.files["file"]
        if not file or not file.filename:
            return jsonify(ok=False, error="No file selected"), 400

        return jsonify(ok=True, attachment=files.save_upload(file))

    return app


app = create_app()
socketio = SocketIO(app, cors_allowed_origins="*")
bus.init(socketio)
sockets.register(socketio)


if __name__ == "__main__":
    # host=0.0.0.0 makes the server reachable from other machines on the LAN.
    # Override with PORT=5050 python app.py if 5000 is already taken.
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "5000"))
    socketio.run(app, host=host, port=port, debug=False, allow_unsafe_werkzeug=True)
