FROM python:3.12-slim

# openssl makes the switch's self-signed certificate at startup.
RUN apt-get update && apt-get install -y --no-install-recommends openssl && \
    rm -rf /var/lib/apt/lists/* && \
    useradd --no-create-home switch

WORKDIR /switch
COPY switch.py ./
USER switch

ENTRYPOINT ["python", "switch.py"]
