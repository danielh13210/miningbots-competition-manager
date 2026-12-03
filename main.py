import os

from instances import *

import datetime

from flask import Flask, render_template, redirect, url_for, request, abort, send_from_directory, session
from flask.sessions import SecureCookieSessionInterface
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user

from datetime import timedelta, datetime, timezone

from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base
import argon2

import re
submission_matcher = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}\.zip$")

import zipfile

from urllib.parse import urlparse

engine=create_engine(os.environ['POSTGRES_CONNECT_URI'])

Base = declarative_base()

class UserEntry(Base):
    from sqlalchemy import Column, String
    __tablename__ = "users"

    id = Column(String, primary_key=True)
    password = Column(String, nullable=False) # not the password, the hex hash
    uploaddir = Column(String, nullable=False)

class PlayerEntry(Base):
    from sqlalchemy import Column, String, BigInteger, ForeignKey, PrimaryKeyConstraint
    __tablename__ = "players"

    name = Column(String, nullable=False)
    instance = Column(String, nullable=False)
    uploaddir = Column(String, nullable=False)
    ownerID = Column(String, ForeignKey("users.id"), nullable=False)
    instance_observer_key = Column(BigInteger, nullable=False)
    testserver = Column(String, nullable=False)
    __table_args__ = (
        PrimaryKeyConstraint("instance","name"),
    )

Base.metadata.create_all(engine)

ph=argon2.PasswordHasher()
DUMMY_HASH=ph.hash("")

import redis
_redis_pool = None

def get_redis_client():
    """
    Lazy initialization. This guarantees the Connection Pool is spawned
    separately inside the memory space of whichever Gunicorn worker calls it.
    """
    global _redis_pool
    if _redis_pool is None:
        # max_connections limits the capacity PER WORKER
        _redis_pool = redis.ConnectionPool.from_url(
            os.environ.get("REDIS_CONNECT_URI"),
            decode_responses=True,
            max_connections=10
        )
    return redis.Redis(connection_pool=_redis_pool)

def get_cookie_expiry_timestamp(raw_cookie_string: str) -> int:
    """
    Parses a raw classic Flask session cookie, extracts its creation time,
    and returns the absolute Unix epoch timestamp of its exact expiration.
    """
    session_interface = SecureCookieSessionInterface()
    serializer = session_interface.get_signing_serializer(app)

    # Get your configured session duration in total seconds (e.g., 604800)
    max_age_seconds = int(app.permanent_session_lifetime.total_seconds())

    # loads_with_timestamp decrypts and extracts the birth datetime of the cookie
    _, created_at_datetime = serializer.loads(
        raw_cookie_string,
        max_age=max_age_seconds,
        return_timestamp=True  # ◄── This forces the return of the creation stamp
    )

    # Convert the creation datetime to a standard Unix Epoch Integer
    created_at_epoch = int(created_at_datetime.timestamp())

    # Absolute Expiry = Born Timestamp + Allowed Lifespan
    absolute_expiry_epoch = created_at_epoch + max_age_seconds
    return absolute_expiry_epoch



def check_user(id,password):
    with engine.connect() as conn:
        result = conn.execute(
            text("SELECT password FROM users WHERE id = :id"),
            {"id": id}
        )
        password_hash=result.scalar()
        try:
            ph.verify(password_hash or DUMMY_HASH,password)
            return password_hash is not None
        except argon2.exceptions.VerifyMismatchError:
            return False


def get_player_data(user,include_global_data=False):
    ownerID=user.id
    with engine.connect() as conn:
        if include_global_data:
            player=conn.execute(text("SELECT username, name, instance, instance_observer_key, instance_config_dir FROM players WHERE \"ownerID\"=:ownerID"),{"ownerID":ownerID}).fetchone()
        else:
            player=conn.execute(text("SELECT username, name, instance FROM players WHERE \"ownerID\"=:ownerID"),{"ownerID":ownerID}).fetchone()
    return player
app = Flask(__name__)
app.secret_key = os.environ['SECRET_KEY']  # Load secret key from env
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=5)

this_domain=os.environ['SERVICE_FQDN_MININGBOTS_COMPETITION_MANAGER']

login_manager = LoginManager()
login_manager.init_app(app)

# wrapper for login required routes
def login_view(route,*args,**kwargs):
    def wrapper(view):
        login_manager.login_view = route
        return app.route(route,*args,**kwargs)(view)
    return wrapper

def is_testserver_running(user):
    ownerID,player,instance = get_player_data(user)
    return is_running(ownerID,player,instance)

# Example user model
class User(UserMixin):
    def __init__(self, id, session_id):
        self.id = id
        self.session_id=int(session_id)

    def get_id(self):
        return self.id+'-'+str(self.session_id)

@app.before_request
def force_permanent_session_lifecycle():
    """
    By setting this here, Flask is forced to treat the current browser cookie
    as long-lived, injecting the Max-Age and Expires headers automatically
    on the outgoing HTTP response.
    """
    session.permanent = True

# User loader callback
@login_manager.user_loader
def load_user(user_id):
    components=user_id.split('-')
    user_id='-'.join(components[:-1])
    session_id=int(components[-1])
    redis_client=get_redis_client()
    if redis_client.get(f'cm-session-{session_id}') is None:
       with engine.connect() as conn:
           expiry=conn.execute(text("SELECT expiry FROM sessions WHERE id=:id"),{"id":session_id}).scalar()
           if expiry is None:
               session.pop("_user_id", None)
               session.pop("_fresh", None)
               session.pop("session_token", None)
               return None
           else:
               redis_client.set(f'cm-session-{session_id}','',pxat=expiry)
               if datetime.now(timezone.utc)>=expiry: return None
    # this session is permitted
    return User(user_id,session_id)

@app.route("/login",methods=['GET'])
@login_view('/login')
def login():
    from urllib.parse import urlparse
    if current_user.is_authenticated:
        next=request.args.get('next')
        if next and urlparse(next).netloc in ('',this_domain): # no netloc means this site, so only allow explicit this page or implicit
            return redirect(next)
        else:
            return redirect('/')
    return render_template("login.html")

@app.route("/login", methods=['POST'])
def login_post():
    username = request.form.get('userID')
    password = request.form.get('password')
    if check_user(username,password):
        import secrets
        session_id=secrets.randbits(63)
        login_user(User(id=username,session_id=session_id))
        with engine.connect() as conn:
            conn.begin()
            conn.execute(text("INSERT INTO sessions (id,user_name,expiry) VALUES (:id,:username,NOW()+:interval)"),{"id":session_id,"username":username,"interval":app.config['PERMANENT_SESSION_LIFETIME']})
            conn.commit()
        next=request.args.get('next')
        return redirect(next if next and urlparse(next).netloc in ('',this_domain) else '/')
    else:
        return render_template("login.html",error="Login incorrect")


@app.route("/")
@login_required
def protected():
    return render_template("index.html", username=current_user.id)

@app.route("/competitionserver")
@login_required
def competitionserver():
    return render_template("competitionserver.html", username=current_user.id)

@app.route("/config/<string:filename>")
@app.route("/submission/<string:filename>")
def config(filename):
    instanceOwner, player, instance = get_player_data(current_user)
    uploaddir = os.path.join('/tmp', f'{instanceOwner}-{instance}-{player}')
    if not os.path.exists(os.path.join(uploaddir, filename)):
        abort(404)
    return send_from_directory(uploaddir, filename)

@app.route("/testserver")
@login_required
def testserver():
    ownerID, player, instance = get_player_data(current_user)
    if container:=get_testserver_info(ownerID, player, instance):
        return render_template("testserver.html", player=player, frontend_url=os.environ['fe_host'], server_url=f'https://{get_url(container)}', isrunning=is_running(container), observer_key=get_observer_key(container), username=current_user.id)
    else:
        return render_template("testserver.html", player=player, frontend_url=os.environ['fe_host'], server_url=None, isrunning=False, observer_key=None, username=current_user.id)


@app.route("/logout")
@login_required
def logout():
    get_redis_client().delete(f'cm-session-{current_user.session_id}')
    with engine.connect() as conn:
        conn.begin()
        conn.execute(text("DELETE FROM sessions WHERE id=:id"),{"id":current_user.session_id})
        conn.commit()
    logout_user()
    return redirect("/login")

from flask import jsonify

@app.route('/testserver/start',methods=['POST'])
@login_required
def start():
    ownerID, player, instance, instance_observer_key, instance_config_dir = get_player_data(current_user,True)
    if not (error:=spawn_player(ownerID, player, instance,instance_observer_key,instance_config_dir))['success']:
        return jsonify({"error":"failed to start container",'rawError': error['rawError']}), 500
    return "", 204

@app.route('/testserver/stop',methods=['POST'])
@login_required
def stop():
    ownerID, player, instance = get_player_data(current_user)
    if not (error:=stop_player(ownerID, player, instance))['success']:
        return jsonify({"error":"failed to stop container",'rawError': error['rawError']}), 500
    return "", 204

@app.route('/submit',methods=['POST'])
@login_required
def submit():
    # Check if submission file exists
    if 'submission' not in request.files or request.files['submission'].filename == '':
        return jsonify({"error": "No submission file provided"}), 400

    # Get upload directory from database
    with engine.connect() as conn:
        result = conn.execute(text("SELECT uploaddir FROM players WHERE \"ownerID\"=:ownerID"),{"ownerID":current_user.id}).fetchone()
        if not result:
            return jsonify({"error": "Player data not found"}), 400
        uploaddir = result[0]

    if not uploaddir or not os.path.exists(uploaddir):
        return jsonify({"error": "Upload directory not accessible"}), 500

    try:
        targetfile = datetime.datetime.now().strftime("%Y-%m-%d-%H-%M-%S")+".zip"
        request.files['submission'].save(os.path.join(uploaddir, targetfile))

        import shutil
        unzipped_dir = os.path.join(uploaddir, 'current-player')
        shutil.rmtree(unzipped_dir, ignore_errors=True)
        os.makedirs(unzipped_dir)

        safe_extract(zipfile.ZipFile(os.path.join(uploaddir, targetfile)), unzipped_dir)
        return render_template("submitsuccess.html", username=current_user.id)
    except Exception as e:
        return jsonify({"error": "Failed to process submission", "details": str(e)}), 500

@app.route("/history")
@login_required
def history():
    # Get upload directory from database
    with engine.connect() as conn:
        result = conn.execute(text("SELECT uploaddir FROM players WHERE \"ownerID\"=:ownerID"),{"ownerID":current_user.id}).fetchone()
        if not result:
            return jsonify({"error": "Player data not found"}), 400
        uploaddir = result[0]

    if not uploaddir or not os.path.exists(uploaddir):
        return jsonify({"error": "Upload directory not accessible"}), 500

    submissions = list(filter(submission_matcher.match, os.listdir(uploaddir)))
    submissions.sort(key=lambda x: datetime.datetime.strptime(x[:-4], "%Y-%m-%d-%H-%M-%S"),reverse=True)
    return render_template("history.html", username=current_user.id, submissions=submissions)

@app.route("/favicon.ico")
def favicon(): return redirect("/static/favicon.ico")
@app.route("/healthcheck")
def healthcheck(): return "",204
