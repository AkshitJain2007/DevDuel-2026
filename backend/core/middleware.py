from django.http import JsonResponse

from .api import error_body


class ApiResponseMiddleware:
    """Cover URL misses, Django-level rejections and errors outside DRF too."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if not request.path_info.startswith("/api/v1/"):
            return response
        content_type = response.get("Content-Type", "").split(";")[0]
        if response.status_code >= 400 and content_type != "application/json":
            if response.status_code >= 500:
                body = error_body("UNAVAILABLE", "Service temporarily unavailable.")
                response = JsonResponse(body, status=503)
            else:
                code, message = {
                    403: ("FORBIDDEN", "Access denied."),
                    404: ("NOT_FOUND", "Resource not found."),
                }.get(response.status_code, ("INVALID", "Invalid request."))
                response = JsonResponse(error_body(code, message), status=response.status_code)
        response["Cache-Control"] = "no-store"
        return response
