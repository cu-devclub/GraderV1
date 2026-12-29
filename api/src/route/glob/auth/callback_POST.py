import mysql.connector
from flask import jsonify, request
from function.loadconfig import config
from datetime import timedelta

from google.oauth2 import id_token
import google.auth.transport.requests
from flask_jwt_extended import create_access_token, set_access_cookies, get_csrf_token

from function.db import get_db

from urllib.parse import urlparse, parse_qs


def main():
    parsed_url = urlparse(request.json['url'])
    query_params = parse_qs(parsed_url.query)
    cred = query_params.get('credential', [None])[0]
    # without an audience the library accepts tokens issued to any Google app, so fail closed
    client_id = config.get("GOOGLE_CLIENT_ID")
    if not client_id:
        print("GOOGLE_CLIENT_ID is not set; rejecting login", flush=True)
        return jsonify({
            'success': False,
            'msg': 'Credentials is not valid.',
            'data': {}
        }), 401

    try:
        # checks Google's signature, issuer, audience and expiry
        id_info = id_token.verify_oauth2_token(
            cred,
            google.auth.transport.requests.Request(),
            client_id,
            clock_skew_in_seconds=10
        )
    except Exception as e:
        print("ID token verification failed:", type(e).__name__, flush=True)
        return jsonify({
            'success': False,
            'msg': 'Credentials is not valid.',
            'data': {}
        }), 401

    if id_info.get("email_verified") is not True or not id_info.get("email"):
        return jsonify({
            'success': False,
            'msg': 'Credentials is not valid.',
            'data': {}
        }), 401

    email = id_info.get("email")
    emailsplit = email.split("@")
    if(not emailsplit[1] in ["chula.ac.th", "student.chula.ac.th"]):
        return jsonify({
            'success': False,
            'msg': 'Only chula email allow',
            'data': {}
        }), 200
    UID = emailsplit[0]
    name = id_info.get("name", UID)
    role = 1 if ("student" in emailsplit[1]) else 2

    USR_data = (email, UID, name, role)

    try:
        conn = get_db()
        cursor = conn.cursor()

        insert_user_query = "INSERT IGNORE INTO user (Email, UID, Name, Role) VALUES (%s, %s, %s, %s)"
        cursor.execute(insert_user_query, USR_data)
        conn.commit()
    except mysql.connector.Error as error:
        conn.rollback()
        return jsonify({
            'success': False,
            'msg': 'Database error.\nPlease contact admin.',
            'data': {}
        }), 200

    expires_access = timedelta(hours=15)


    ac_token_data = {
        "email": email,
        "uid": UID,
        "role": role
    }

    access_token = create_access_token(identity=ac_token_data, expires_delta=expires_access)
    ac_token_data['csrf_token'] = get_csrf_token(access_token)
    resp = jsonify({
        'success': True,
        'msg': '',
        'data': ac_token_data
    })
    set_access_cookies(resp, access_token)

    return resp, 200