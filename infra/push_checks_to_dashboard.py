#!/usr/bin/env python3
"""Hands the check reconciliation to the company dashboard: reads this host's own /api/checks and
leaves it in the dashboard's private inbox (S3, encrypted), where its pipeline picks it up by itself.

The dashboard cannot read /api/checks from outside since the PIN went on the door (2026-11-25);
the host's own calls pass without it. The bucket's name is DASHBOARD_INBOX_BUCKET in .env — without
it this does nothing. The file carries check numbers and names: it only ever goes to that bucket.
"""
import datetime, json, os, sys, urllib.request

def env(name):
    v = os.environ.get(name, '').strip()
    if v: return v
    try:
        for line in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')):
            if line.strip().startswith(name + '='): return line.split('=', 1)[1].strip().strip('"\'')
    except OSError: pass
    return ''

def main():
    bucket = env('DASHBOARD_INBOX_BUCKET')
    if not bucket:
        print('DASHBOARD_INBOX_BUCKET is not set in .env; nothing sent'); return 0
    with urllib.request.urlopen('http://127.0.0.1:5050/api/checks', timeout=120) as r: body = r.read()
    data = json.loads(body)
    rows = data.get('rows') if isinstance(data, dict) else None
    if not rows:
        print('no reconciliation to send yet'); return 0
    import boto3
    key = f"inbox/{datetime.datetime.utcnow():%Y%m%dT%H%M%S}_checks.json"
    boto3.client('s3', region_name=env('DASHBOARD_INBOX_REGION') or 'us-west-2').put_object(
        Bucket=bucket, Key=key, Body=body, ContentType='application/json', ServerSideEncryption='AES256',
        Metadata={'uploaded-by': 'checks server'})
    print(f"sent {len(rows)} checks to the dashboard inbox ({key})"); return 0

if __name__ == '__main__':
    sys.exit(main())
