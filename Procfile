release: AIRWISE_ENV=production flask --app app db upgrade
web: AIRWISE_ENV=production gunicorn --bind 0.0.0.0:$PORT app:app
