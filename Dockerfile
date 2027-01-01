FROM aiogram/telegram-bot-api:10.3

RUN apk add --no-cache bash ca-certificates python3 py3-pip libpq \
    libjpeg-turbo zlib freetype libpng libwebp tiff libarchive-tools \
    && python3 -m venv /opt/bot
ENV PATH="/opt/bot/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN apk add --no-cache --virtual .python-build build-base python3-dev libffi-dev postgresql-dev \
    jpeg-dev zlib-dev freetype-dev libpng-dev libwebp-dev tiff-dev \
    && pip install --no-cache-dir -r requirements.txt \
    && apk del .python-build
COPY . .
RUN sed -i 's/\r$//' /app/railway-start.sh
ENTRYPOINT ["/bin/bash", "/app/railway-start.sh"]
