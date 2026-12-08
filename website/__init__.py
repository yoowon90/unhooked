import logging
import os
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_jwt_extended import JWTManager
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from config import Config, ProductionConfig, DevelopmentConfig
import datetime

db = SQLAlchemy()
jwt = JWTManager()
# storage_uri='memory://' is the explicit form of the default in-memory store
# and silences Flask-Limiter's "no storage specified" startup warning. This
# app is single-process self-hosted, so in-memory is appropriate — rate-limit
# state lives only for the lifetime of the process. Switch to redis://... if
# we ever scale to multiple workers.
limiter = Limiter(key_func=get_remote_address, default_limits=[], storage_uri='memory://')

def create_app():
    # initialize the Flask app
    app = Flask(__name__)
    app.logger.getChild('url_extraction').setLevel(logging.INFO)
    # Load base configuration first
    app.config.from_object(Config)

    # Load configuration based on FLASK_ENV
    flask_env = os.getenv('FLASK_ENV')
    print(f'Flask env: {flask_env}')
    if flask_env == 'production':
        app.config.from_object(ProductionConfig)
    elif flask_env == 'development':
        app.config.from_object(DevelopmentConfig)


    db.init_app(app)
    jwt.init_app(app)
    limiter.init_app(app)
    migrate = Migrate(app, db)

    from .views import views
    from .auth import auth
    from .reports import reports
    from .api import api
    from .connectors import connectors
    from .backfill import backfill

    app.register_blueprint(views, url_prefix='/')
    app.register_blueprint(auth, url_prefix='/')
    app.register_blueprint(reports, url_prefix='/')
    app.register_blueprint(api, url_prefix='/api/v1')
    app.register_blueprint(connectors, url_prefix='/')
    app.register_blueprint(backfill, url_prefix='/')

    from .models import User, Note, WishItem

    # SKIP_DB_CREATE_ALL=1 disables the auto-create so `flask db migrate` can
    # autogenerate against the real DB state — otherwise create_all() creates
    # any new tables at import time and autogenerate sees an empty diff.
    if os.getenv('SKIP_DB_CREATE_ALL') != '1':
        with app.app_context():
            db.create_all()

    login_manager = LoginManager()
    login_manager.login_view = 'auth.login'
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(id):
        return User.query.get(int(id))

    return app

def create_database(app):
    db_name = app.config['DB_NAME']
    if not os.path.exists('website/' + db_name):
        with app.app_context():  # https://stackoverflow.com/questions/44941757/sqlalchemy-exc-operationalerror-sqlite3-operationalerror-no-such-table
            db.create_all()
        print('Created Database!')

def debug(text):
    print(f"DEBUG | Type: {(type(text))} Text: {text}")
    return ''

class Format:

    def __init__(self):
        pass

    def format_time(self, timedelta: datetime.timedelta):
        if timedelta is None:
            return ""
        else:
            try:
                if timedelta.days > 0:
                    leftover_seconds = timedelta - datetime.timedelta(days=timedelta.days)
                    return f"{timedelta.days} day ago" if timedelta.days == 1 else f"{timedelta.days}d ago"

                elif timedelta.seconds > 3600:  # 1 hour
                    return f"{timedelta.seconds // 3600} hrs ago"

                elif timedelta.seconds > 60:
                    return f"{timedelta.seconds // 60} mins ago"

                else:
                    return f"{timedelta.seconds} secs ago"
            except:
                print(f"Error in format_time: {timedelta}")
                return f"{timedelta.day} day"

    def format_tag(self, tag):
        if tag is None or tag.strip() == "":
            return ""
        else:
            return "#" + tag

    def format_money(self, money):
        def add_commas(money):
            if len(money) <= 3:
                return money
            return add_commas(money[:-3]) + ',' + money[-3:]

        money = str(money)
        if "." in money:
            dollars = money.split(".")[0]
            cents = money.split(".")[1]
            if len(cents) == 1:
                cents += "0"
        else:
            dollars = money
            cents = "00"


        money = add_commas(dollars) + "." + cents
        return money


    def format_description(self, description):
        if description is None or description.strip() == "":
            return ""
        else:
            return "\n" + description

    def format_last_purchase_date(self, last_purchase_date):
        # last_purchase_date is defined using datetime.datetime.now()
        if last_purchase_date is None:
            # grab last purchase date from purchase list
            return ""
        return last_purchase_date.strftime("%Y-%m-%d %H:%M:%S")

    def format_report_date(self, report_date):
        return report_date.strftime("%Y-%m-%d")

    def format_datetime(self, datetime):
        return datetime.strftime("%Y-%m-%d %H:%M:%S") if datetime is not None else ""
