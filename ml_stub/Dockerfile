FROM python:3.12-slim-bookworm@sha256:0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4
WORKDIR /srv/ml
COPY server.py ./server.py
USER 10001:10001
EXPOSE 8080
CMD ["python", "server.py"]
