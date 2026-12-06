"""The agentop service: owns sessions and exposes them over HTTP and WebSocket at /api/v3 (service/v3/)."""

# The API's revision. Bump it when the API gains something a client may use;
# it only ever grows. A client built for a lower one tells the user to update.
API_VERSION = 2
