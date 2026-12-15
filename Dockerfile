# Apify Python base image (includes the Apify SDK runtime conventions).
# Pure-HTTP Actor: no browser, no proxy needed -> cheapest compute tier.
FROM apify/actor-python:3.12

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./

CMD ["python3", "-m", "src"]
