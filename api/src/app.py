# SYS
import os
from tabulate import tabulate
from colorama import Fore, Style
from importlib import import_module

# Flask
from flask_cors import CORS
from flask import app, Flask, Response, g, send_from_directory, jsonify, request
from flask_jwt_extended import JWTManager, verify_jwt_in_request, get_jwt_identity, jwt_required

# Metrics
from prometheus_client import start_http_server
from prometheus_flask_exporter import PrometheusMetrics

# Google
# from function.google import secret_key

from function.db import get_db, get_dbdict
from function.loadconfig import config, UPLOAD_FOLDER, isDev
from function.publish_job import start_orphan_sweep
from function.tracing import init_tracing


# list route file
def tree_route(startpath):
    ListRoute = []
    for root, dirs, files in os.walk(startpath):
        if (not "__pycache__" in root) and len(files) != 0:
            for f in files:
                if f.endswith(".py"):
                    ListRoute.append(root.replace('\\', '.').replace('/', '.') + '.' + f.replace('.py', '')) # Windows using \ in file part but linux use / so that why it have to replace both / and \ to .
    return ListRoute

list_route = tree_route('route')

# loop import route
gbl = globals()
for i in list_route:
    gbl[i] = import_module(i)

# init api server
app = Flask(__name__)

# path=None: never add /metrics to the public app, it is served on its own port below.
# Grouped by url_rule so that probing random paths cannot create unbounded label values.
PrometheusMetrics(app, path=None, group_by='url_rule')

# no-op unless OTEL_ENABLED=true
init_tracing(app)



if not isDev:
    CORS(app, supports_credentials=True, resources={r"/*": {"origins": config['DOMAIN']}})
else: 
    CORS(app, supports_credentials=True, resources={r"/*": {"origins": [
        "http://localhost:3000", "http://127.0.0.1:3000",
        "http://localhost:5173", "http://127.0.0.1:5173",
    ]}})

os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1" if isDev else "0" # to allow Http traffic for local dev

# setup JWT
app.config['JWT_TOKEN_LOCATION'] = ['cookies']
app.config['JWT_COOKIE_CSRF_PROTECT'] = True
app.config['JWT_SECRET_KEY'] = config['JWT_SECRET_KEY']
app.config['JWT_COOKIE_SAMESITE'] = "None"
app.config['JWT_COOKIE_SECURE'] = True
# prod and test share one hostname behind the proxy, so their cookies are scoped by path
app.config['JWT_ACCESS_COOKIE_PATH'] = config.get('JWT_ACCESS_COOKIE_PATH') or '/'
app.config['JWT_ACCESS_CSRF_COOKIE_PATH'] = config.get('JWT_ACCESS_CSRF_COOKIE_PATH') or '/'

app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

jwt = JWTManager(app)

# setup google authen
# app.secret_key = secret_key

# add route to /
@app.route('/')
def index():
    return Response("I'm a teapot so I sent 418 error.", status=418, mimetype='application/json')


@app.before_request
def before_request():
    g.db = get_db()
    g.dbdict = get_dbdict()
    
    # Custom Logging
    try:
        verify_jwt_in_request(optional=True)
        email = get_jwt_identity() or "Unauthenticated"
    except Exception:
        email = "Unauthenticated"
        
    # X-Real-IP is client-controllable unless the request came through the proxy, which overwrites it
    real_ip = request.headers.get('X-Real-IP', request.remote_addr)
    if request.method != 'OPTIONS':
        app.logger.info(f"User: {email} | IP: {real_ip} | Method: {request.method} | Path: {request.path}")


@app.teardown_request
def teardown_request(exception=None):
    db = g.pop('db', None)
    if db is not None:
        db.close()
        
    dbdict = g.pop('dbdict', None)
    if dbdict is not None:
        dbdict.close()

def is_unsafe_filename(filename):
    return '/' in filename or '\\' in filename or '..' in filename

# loaded by <img> tags: the browser sends the JWT cookie, and GET needs no CSRF token
@app.route('/Thumbnail/<filename>')
@jwt_required()
def get_image_thumbnail(filename):
    if is_unsafe_filename(filename):
        return "Invalid file name", 400
    return send_from_directory(os.path.join(UPLOAD_FOLDER, 'Thumbnail'), filename)

@app.route("/image/<filename>", methods=["GET"])
@jwt_required()
def get_image(filename):
    if is_unsafe_filename(filename):
        return "Invalid file name", 400

    image_extensions = {'png', 'jpg', 'jpeg', 'gif'}
    file_extension = filename.split('.')[-1]
    
    # Check if the file extension is in the set of allowed image extensions
    if file_extension.lower() in image_extensions:
        return send_from_directory(os.path.join(UPLOAD_FOLDER, 'Thumbnail'), filename, mimetype=f"image/{file_extension}")
    else:
        return "Invalid image file format", 400  # Return a 400 Bad Request status for invalid image formats

@jwt.unauthorized_loader
def custom_unauthorized_response(callback):
    return jsonify({
        'success': False,
        'msg':"Unauthorized."
    }), 401

@jwt.invalid_token_loader
def custom_invalid_token_response(callback):
    return jsonify({
        'success': False,
        'msg':"Invalid token."
    }), 401

@jwt.expired_token_loader
def custom_expired_token_response(jwt_header, jwt_payload):
    return jsonify({
        'success': False,
        'msg': "Expired token."
    }), 401

mount_info = []

# loop add route to api server
for i in gbl['list_route']:
    x = i.split("_")
    route_path = '/'+x[0].replace('route.', '').replace('.', '/')
    app.add_url_rule(route_path, i, gbl[i].main, methods=x[1].split("-"))
    mount_info.append([Fore.GREEN + x[0], Fore.CYAN + x[1], Fore.YELLOW + route_path + Style.RESET_ALL])
    if '/Student/' in route_path or route_path.endswith('/Student'):
        alt_path = route_path.replace('/Student', '/student')
        app.add_url_rule(alt_path, i + "_alt_student", gbl[i].main, methods=x[1].split("-"))
    elif '/student/' in route_path or route_path.endswith('/student'):
        alt_path = route_path.replace('/student', '/Student')
        app.add_url_rule(alt_path, i + "_alt_Student", gbl[i].main, methods=x[1].split("-"))

@app.errorhandler(Exception)
def handle_exception(e):
    app.logger.error(f"Unhandled Exception: {e}", exc_info=True)
    return jsonify(success=False, msg="Internal Server Error", error="Internal server error"), 500

print(tabulate(mount_info, headers=['Route', 'Method', "Path"]))

import logging
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

app.logger.setLevel(logging.INFO)

# re-enqueue submissions that never got graded (background thread, `flask run` skips __main__)
start_orphan_sweep()

# Prometheus exposition on an internal-only port (not routed by the proxy)
def start_metrics_server():
    if os.environ.get('METRICS_ENABLED', 'true').lower() != 'true':
        return
    # with the debug reloader this module is also loaded by the watcher process, which
    # serves no requests: only the serving child may take the port
    debug = os.environ.get('FLASK_DEBUG', '').lower() not in ('', '0', 'false', 'no')
    reloader = debug or (__name__ == "__main__" and isDev)
    if reloader and os.environ.get('WERKZEUG_RUN_MAIN') != 'true':
        return
    try:
        start_http_server(9090)
    except OSError as e:
        app.logger.warning(f"Metrics server not started: {e}")

start_metrics_server()

# start api server
if __name__ == "__main__":
    app.run(debug=isDev, host=config['HOST'], port=int(config['PORT']))

    