def preprocess_api_endpoints(endpoints, **kwargs):
    """Limit the schema to the main v1 API, not the separate Vigil API."""
    return [
        endpoint
        for endpoint in endpoints
        if endpoint[0].startswith("/api/v1/") and not endpoint[0].startswith("/api/v1/vigil/")
    ]
