ARG BUILD_FROM
# Schlankes Alpine statt HA-Basisbild: kein s6 nötig (init: false), nur Python, Git und SSH.
FROM alpine:3.21
RUN apk add --no-cache python3 py3-yaml py3-aiohttp git openssh-client
COPY ec_deploy.py rueckweg.py /
CMD ["python3", "-u", "/ec_deploy.py"]
