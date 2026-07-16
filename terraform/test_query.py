import json
import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

URL = "https://64avzmgwyx7meirpdznvzb7uju0lashr.lambda-url.us-east-1.on.aws/"
REGION = "us-east-1"
SERVICE = "lambda"

body = json.dumps({"question": "What is on the Tax Notes Sheet for TY2024?"})

session = boto3.Session()
creds = session.get_credentials().get_frozen_credentials()

req = AWSRequest(method="POST", url=URL, data=body, headers={"Content-Type": "application/json"})
SigV4Auth(creds, SERVICE, REGION).add_auth(req)

resp = requests.post(URL, headers=dict(req.headers), data=body)
print(resp.status_code)
print(json.dumps(resp.json(), indent=2))