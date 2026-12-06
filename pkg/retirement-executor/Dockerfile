FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG CORE_REVISION
ENV HYOPS_CONTROLLER_REVISION=${CORE_REVISION}
LABEL org.opencontainers.image.revision=${CORE_REVISION}
WORKDIR /opt/hyops
COPY hyops/ hyops/
COPY LICENSE NOTICE ./
COPY adapters/postgresql-retirement/hyops_postgresql_retirement.py ./
COPY kubectl /usr/local/bin/kubectl
RUN chmod 0555 /usr/local/bin/kubectl && chmod -R a=rX /opt/hyops
USER 65532:65532
ENTRYPOINT ["python", "-E", "-s", "-B", "/opt/hyops/hyops_postgresql_retirement.py"]
