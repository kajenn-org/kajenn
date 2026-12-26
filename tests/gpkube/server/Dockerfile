# The server image of the gpkube trial: the official one of kajenn (Dockerfile
# at the root), on the base and with the versions that qualify.py chooses.
#
# The folder "wheels" has the wheel and constraints.txt, which qualify.py writes.
ARG PYTHON_BASE
FROM ${PYTHON_BASE}

ARG PIP_VERSION
RUN python -m pip install --no-cache-dir "pip==${PIP_VERSION}"

COPY --from=wheels *.whl constraints.txt /tmp/wheels/
RUN python -m pip install --no-cache-dir --constraint /tmp/wheels/constraints.txt \
        /tmp/wheels/*.whl kajenn-db \
    && python -m pip check \
    && rm -rf /tmp/wheels \
    && useradd --uid 10001 --create-home kajenn

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
USER 10001
EXPOSE 8080

ENTRYPOINT ["kajenn", "serve", "--host", "0.0.0.0", "--port", "8080"]
CMD ["/app/config.py"]
