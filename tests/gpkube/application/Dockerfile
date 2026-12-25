# The image of the application of the gpkube trial: the same kajenn wheel as
# the server image, and a package that the server does not have.
#
#   docker buildx build --build-context wheels=<folder of the wheel> \
#     --build-arg VERSION=1 tests/gpkube/application
FROM python:3.12-slim

COPY --from=wheels *.whl /tmp/wheels/
RUN pip install --no-cache-dir /tmp/wheels/*.whl \
    && pip check \
    && rm -rf /tmp/wheels \
    && useradd --uid 10002 --create-home shop

COPY shop.py /opt/shop/shop.py
# The last layers: two versions differ only here.
ARG VERSION
ENV PYTHONPATH=/opt/shop PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SHOP_VERSION=$VERSION
USER 10002

ENTRYPOINT ["python", "-P", "-m", "kajenn.remote"]
