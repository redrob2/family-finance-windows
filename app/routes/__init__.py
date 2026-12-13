def register_blueprints(app):
    from .auth import bp as auth_bp
    from .main import bp as main_bp
    from .settings import bp as settings_bp
    from .data import bp as data_bp
    from .alerts import bp as alerts_bp
    from .invest import bp as invest_bp
    from .review import bp as review_bp
    from .plan import bp as plan_bp
    from .ai import bp as ai_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(data_bp)
    app.register_blueprint(alerts_bp)
    app.register_blueprint(invest_bp)
    app.register_blueprint(review_bp)
    app.register_blueprint(plan_bp)
    app.register_blueprint(ai_bp)
