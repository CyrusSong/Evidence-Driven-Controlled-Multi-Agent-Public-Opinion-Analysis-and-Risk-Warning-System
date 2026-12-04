"""Connection options used by the workbench's Kafka producer and consumers."""

import os


def kafka_connection_options() -> dict[str, str]:
    protocol = os.getenv("SHANGYU_KAFKA_SECURITY_PROTOCOL", "PLAINTEXT").upper()
    if protocol not in {"PLAINTEXT", "SSL", "SASL_SSL"}:
        raise ValueError("Invalid SHANGYU_KAFKA_SECURITY_PROTOCOL")
    options = {"security_protocol": protocol}
    if protocol != "PLAINTEXT":
        for name, option in (
            ("CA_FILE", "ssl_cafile"), ("CERT_FILE", "ssl_certfile"), ("KEY_FILE", "ssl_keyfile"),
        ):
            if value := os.getenv(f"SHANGYU_KAFKA_{name}"):
                options[option] = value
        if ("ssl_certfile" in options) != ("ssl_keyfile" in options):
            raise ValueError("Kafka TLS client certificate and key must be configured together")
    if protocol == "SASL_SSL":
        mechanism = os.getenv("SHANGYU_KAFKA_SASL_MECHANISM", "SCRAM-SHA-512").upper()
        username = os.getenv("SHANGYU_KAFKA_SASL_USERNAME")
        password = os.getenv("SHANGYU_KAFKA_SASL_PASSWORD")
        if not username or not password or mechanism not in {"PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"}:
            raise ValueError("Invalid Kafka SASL credentials or mechanism")
        options.update(sasl_mechanism=mechanism, sasl_plain_username=username, sasl_plain_password=password)
    return options
