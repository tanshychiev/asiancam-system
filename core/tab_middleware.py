from django.http import HttpResponse


class InternalTabCompanyMiddleware:
    """Reject a marked internal-tab POST after the working company changes."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == 'POST' and request.user.is_authenticated:
            marker = request.POST.get('ac_tab_company')
            if marker is not None and marker != str(request.session.get('selected_company_id') or ''):
                return HttpResponse('Working company changed. Reload AsianCam before saving.', status=409)
        return self.get_response(request)
