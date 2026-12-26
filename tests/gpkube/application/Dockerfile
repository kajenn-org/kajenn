# The image of the application of the gpkube trial: the same kajenn wheel as
# the server image, and a package that the server does not have.
#
# The folder "wheels" has the wheel and constraints.txt, which qualify.py writes.
ARG PYTHON_BASE
FROM ${PYTHON_BASE}

ARG PIP_VERSION
RUN python -m pip install --no-cache-dir "pip==${PIP_VERSION}"

COPY --from=wheels *.whl constraints.txt /tmp/wheels/
RUN python -m pip install --no-cache-dir --constraint /tmp/wheels/constraints.txt \
        /tmp/wheels/*.whl \
    && python -m pip check \
    && rm -rf /tmp/wheels \
    && useradd --uid 10002 --create-home shop

COPY shop.py /opt/shop/shop.py
# The last layers: two versions differ only here.
ARG VERSION
ENV PYTHONPATH=/opt/shop PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SHOP_VERSION=$VERSION
USER 10002

ENTRYPOINT ["python", "-P", "-m", "kajenn.remote"]
