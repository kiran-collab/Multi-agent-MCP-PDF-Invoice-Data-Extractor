# One image for every role; pick the role with the command:
#   docker run invoice-agents serve orchestrator|files|extraction|ui
FROM python:3.11-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /src
COPY requirements.lock ./
RUN pip install -r requirements.lock
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-deps .

FROM python:3.11-slim
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOG_FORMAT=json
RUN useradd --create-home --uid 10001 app
COPY --from=build /opt/venv /opt/venv
USER app
WORKDIR /home/app
# Box MCP in containers: prefer BOX_MCP_TRANSPORT=http. For stdio, extend this
# image to install your Box MCP server binary and set BOX_MCP_COMMAND.
ENTRYPOINT ["invoice-agents"]
CMD ["serve", "orchestrator"]
