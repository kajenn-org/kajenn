# The image of the application container of the trial: a separate process from the
# server image, the same kajenn wheel, and a package the server does not have.
#
#   docker build --build-context wheels=dist tests/containers/application
FROM python:3.15-slim

COPY --from=wheels *.whl /tmp/wheels/
RUN pip install --no-cache-dir /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels \
    && useradd --uid 10002 --create-home shop

COPY shop.py /opt/shop/shop.py
ARG VERSION=1
ENV PYTHONPATH=/opt/shop PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SHOP_VERSION=$VERSION
USER shop

ENTRYPOINT ["python", "-P", "-m", "kajenn.remote"]
