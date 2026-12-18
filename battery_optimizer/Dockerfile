FROM python:3.13.18-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --upgrade pip --quiet
RUN pip install --no-cache-dir -r requirements.txt
 
COPY entrypoint.sh ./
RUN chmod +x entrypoint.sh

CMD ["/bin/sh", "entrypoint.sh"]
