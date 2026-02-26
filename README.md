# Wayfinder Backend (AWS CDK)

This repo deploys the Wayfinder backend to AWS using CDK:
- Lambda function from `backend/lambda/app.py`
- API Gateway endpoint: `POST /chat`
- DynamoDB tables used by the Lambda

## Prerequisites

- Python 3.11+
- Node.js + AWS CDK CLI (`npm i -g aws-cdk`)
- AWS CLI installed and authenticated (active session/profile)

## Activate AWS CLI session

Before deploy, make sure your AWS CLI is logged in and targeting the correct account.

Example:

```bash
# if using SSO
aws sso login --profile <your-profile>
export AWS_PROFILE=<your-profile>

# verify active account
aws sts get-caller-identity
```

## Install (CDK app)

```bash
cd infra/cdk
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Install (Lambda local dev)

If you open `backend/lambda/app.py` locally, install Lambda dependencies in a local venv:

```bash
cd backend/lambda
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

`backend/lambda/requirements.txt` includes:
- `boto3`
- `urllib3`

If your editor still shows unresolved imports, switch the Python interpreter to this `.venv`.

## Deploy

You must provide:
- AWS deploy region (`awsRegion`)
- Bedrock runtime region (`bedrockRegion`)
- Bedrock model/inference profile ID (`bedrockModelId`)

```bash
cdk bootstrap -c awsRegion=us-west-2

cdk deploy \
  -c awsRegion=us-west-2 \
  -c bedrockRegion=us-west-2 \
  -c bedrockModelId=arn:aws:bedrock:us-west-2:<account-id>:inference-profile/<profile-id>
```

## Alternative: environment variables

You can pass values using env vars instead of `-c` flags:

```bash
AWS_REGION=us-west-2 \
BEDROCK_REGION=us-west-2 \
BEDROCK_MODEL_ID=arn:aws:bedrock:us-west-2:<account-id>:inference-profile/<profile-id> \
cdk deploy
```

## Notes for teammates

- Every developer can deploy to their own AWS account with their own credentials.
- Use your own Bedrock model/inference profile ARN for your account and region.
- If `bedrockModelId` / `BEDROCK_MODEL_ID` is missing, deployment will fail fast by design.
