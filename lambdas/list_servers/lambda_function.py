import base64
import hashlib
import hmac
import json
import os
import time
from http import HTTPStatus

import boto3
import psycopg2
from psycopg2 import errors

REGION = "us-east-1"
ec2_client = boto3.client("ec2", region_name=REGION)
rds_client = boto3.client("rds", region_name=REGION)
secrets_client = boto3.client("secretsmanager", region_name=REGION)

DB_INSTANCE_ID = os.environ.get("DB_INSTANCE_ID", "minecraft-db-instance")
MINECRAFT_PORT = 25565
# secreto con el que login_user firma los tokens
JWT_SECRET_ID = os.environ.get("JWT_SECRET_ID", "minecraft-jwt-secret")


class AuthError(Exception):
    """Token ausente, mal formado, con firma incorrecta o vencido."""


_jwt_secret = None


# se lee una vez por contenedor de lambda, no en cada peticion
def get_jwt_secret():
    global _jwt_secret
    if _jwt_secret is None:
        _jwt_secret = secrets_client.get_secret_value(SecretId=JWT_SECRET_ID)[
            "SecretString"
        ]
    return _jwt_secret


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# saca el token del header "Authorization: Bearer <token>"
def get_bearer_token(event):
    headers = event.get("headers") or {}
    for name, value in headers.items():
        if name.lower() == "authorization":
            scheme, _, token = str(value).strip().partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
    raise AuthError("Falta el token de autenticacion")


# valida el token que emitio login_user y regresa el id del usuario (claim "sub")
def get_authenticated_user_id(event):
    parts = get_bearer_token(event).split(".")
    if len(parts) != 3:
        raise AuthError("Token mal formado")
    header_b64, claims_b64, signature_b64 = parts

    try:
        header = json.loads(b64url_decode(header_b64))
        # solo se acepta HS256, nunca "none" ni otro algoritmo
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            raise AuthError("Algoritmo no soportado")

        expected = hmac.new(
            get_jwt_secret().encode(),
            f"{header_b64}.{claims_b64}".encode(),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(expected, b64url_decode(signature_b64)):
            raise AuthError("Firma invalida")

        claims = json.loads(b64url_decode(claims_b64))
    except ValueError as err:  # base64 o JSON invalido
        raise AuthError("Token mal formado") from err

    if not isinstance(claims, dict):
        raise AuthError("Token mal formado")
    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= time.time():
        raise AuthError("Token vencido")
    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not user_id:
        raise AuthError("Token sin usuario")
    return user_id


def response(status, body):
    return {
        "statusCode": status.value,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


# carga las credenciales de RDS desde secrets manager (mismo patron que create_server)
def get_rds_credentials():
    instance = rds_client.describe_db_instances(DBInstanceIdentifier=DB_INSTANCE_ID)[
        "DBInstances"
    ][0]
    secret = json.loads(
        secrets_client.get_secret_value(
            SecretId=instance["MasterUserSecret"]["SecretArn"]
        )["SecretString"]
    )
    return {
        "host": instance["Endpoint"]["Address"],
        "port": instance["Endpoint"]["Port"],
        "username": secret["username"],
        "password": secret["password"],
        "dbname": instance["DBName"],
    }


def connect_db():
    creds = get_rds_credentials()
    return psycopg2.connect(
        host=creds["host"],
        port=creds["port"],
        database=creds["dbname"],
        user=creds["username"],
        password=creds["password"],
        connect_timeout=10,
    )


# lee los servidores del usuario de la tabla servers que crea create_server
def get_user_servers(user_id):
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT instance_id, server_name, status, created_at FROM servers "
                "WHERE user_id = %s ORDER BY created_at DESC;",
                (user_id,),
            )
            return cur.fetchall()
    except errors.UndefinedTable:
        # todavia no se ha creado ningun servidor
        return []
    finally:
        conn.close()


# estado e IP actuales desde EC2; la IP publica cambia cada vez que se enciende la instancia
def get_live_info(instance_ids):
    if not instance_ids:
        return {}
    # con Filters no falla si alguna instancia ya no existe, a diferencia de InstanceIds
    reservations = ec2_client.describe_instances(
        Filters=[{"Name": "instance-id", "Values": instance_ids}]
    )["Reservations"]
    info = {}
    for reservation in reservations:
        for instance in reservation["Instances"]:
            info[instance["InstanceId"]] = {
                "state": instance["State"]["Name"],
                "publicIp": instance.get("PublicIpAddress"),
                "instanceType": instance.get("InstanceType"),
            }
    return info


def lambda_handler(event, context):
    try:
        try:
            user_id = get_authenticated_user_id(event)
        except AuthError as err:
            print(f"Peticion no autenticada: {err}")
            return response(
                HTTPStatus.UNAUTHORIZED, {"error": "Sesion invalida o expirada"}
            )

        rows = get_user_servers(user_id)
        live = get_live_info([row[0] for row in rows])

        servers = []
        for instance_id, server_name, db_status, created_at in rows:
            info = live.get(instance_id)
            # si la instancia ya no existe en EC2 se reporta como terminada
            status = info["state"] if info else "terminated"
            public_ip = info["publicIp"] if info else None
            servers.append(
                {
                    "serverId": instance_id,
                    "serverName": server_name,
                    "status": status,
                    "dbStatus": db_status,
                    "publicIp": public_ip,
                    "address": f"{public_ip}:{MINECRAFT_PORT}" if public_ip else None,
                    "instanceType": info["instanceType"] if info else None,
                    "createdAt": created_at.isoformat() if created_at else None,
                }
            )

        return response(HTTPStatus.OK, {"userId": user_id, "servers": servers})

    except Exception as e:  # noqa: BLE001
        print(f"Error procesando solicitud: {type(e).__name__}: {e}")
        return response(
            HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal Server Error"}
        )
