import json
import os
import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

def saved_login(who, method='GET', username=None, password=None):
    uid, bearer = who
    try:
        cipher = Fernet(os.environ['NOTICE_CREDENTIAL_KEY_V1'].encode())
        url = os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1/utilities_appfolio_credentials'
        headers = {'apikey': os.environ['SUPABASE_PUBLISHABLE_KEY'], 'Authorization': bearer}
        params = {'user_id': 'eq.' + uid}
        with httpx.Client(timeout=10) as client:
            if method == 'PUT':
                token = cipher.encrypt(json.dumps(['utilities',uid,username,password]).encode()).decode()
                result = client.post(url, headers={**headers,'Prefer':'resolution=merge-duplicates'},json={'user_id':uid,'ciphertext':token})
            elif method == 'DELETE':
                result = client.delete(url,headers=headers,params=params)
            else:
                result = client.get(url,headers=headers,params={**params,'select':'ciphertext'})
            result.raise_for_status()
            if method != 'GET': return None
            rows = result.json()
            if not rows: return None
            scope, owner, name, secret = json.loads(cipher.decrypt(rows[0]['ciphertext'].encode()))
            if scope != 'utilities' or owner != uid: raise ValueError()
            return name, secret
    except (httpx.HTTPError, KeyError, ValueError, InvalidToken, TypeError):
        raise HTTPException(503,'Could not access your AppFolio settings.') from None
