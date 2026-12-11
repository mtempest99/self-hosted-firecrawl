# Firecrawl's official MCP server (npm firecrawl-mcp) in Streamable HTTP mode, pointed at the local front door.
# Published to LAN clients only through the gateway (https://<vm>/mcp, bearer key) via the front door's tool filter.
ARG NODE_IMAGE=node:22-alpine
FROM ${NODE_IMAGE}
ARG MCP_VERSION=3.41.0
RUN npm install -g --omit=dev firecrawl-mcp@${MCP_VERSION} && npm cache clean --force && echo "${MCP_VERSION}" > /mcp-version
USER node
ENV HTTP_STREAMABLE_SERVER=true HOST=0.0.0.0 PORT=3000
EXPOSE 3000
CMD ["firecrawl-mcp"]
