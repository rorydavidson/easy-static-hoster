FROM python:3.12-alpine
WORKDIR /e2e
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY conftest.py test_security.py ./
ENTRYPOINT ["python", "-m", "pytest", "-v", "-p", "no:cacheprovider", "-rf"]
