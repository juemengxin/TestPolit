"""Authenticated endpoints for the HTTP(S) recording proxy."""

from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from .access import projects_for, require_write
from .api_capture import (cancel_api_capture, certificate_path, finish_api_capture,
                          session_payload, start_api_capture)
from .models import ApiCaptureSession


class ApiCaptureViewSet(viewsets.ViewSet):
    def project(self, request):
        project_id = request.data.get('project') or request.query_params.get('project')
        project = get_object_or_404(projects_for(request.user), pk=project_id)
        require_write(request.user, project)
        return project

    def owned(self, request, pk):
        session = get_object_or_404(ApiCaptureSession.objects.select_related('project', 'created_by', 'entity'),
                                    pk=pk, project__in=projects_for(request.user), created_by=request.user)
        require_write(request.user, session.project)
        return session

    @action(detail=False, methods=['get'])
    def current(self, request):
        project = self.project(request)
        session = ApiCaptureSession.objects.filter(project=project, status__in=('starting', 'recording', 'error')).first()
        return Response(session_payload(session) if session else {'active': False})

    @action(detail=False, methods=['get'])
    def history(self, request):
        project = self.project(request)
        sessions = ApiCaptureSession.objects.filter(project=project, status='saved')[:50]
        return Response([session_payload(session, include_network_address=False) for session in sessions])

    @action(detail=False, methods=['post'])
    def start(self, request):
        project = self.project(request)
        result = start_api_capture(request.user, project, request.data.get('allowed_hosts', []),
                                   request.data.get('resource_filter', 'api-only'))
        return Response(result, status=201)

    @action(detail=True, methods=['get'])
    def certificate(self, request, pk=None):
        session = self.owned(request, pk)
        path = certificate_path(session, request.user)
        response = FileResponse(path.open('rb'), as_attachment=True, filename='testpilot-mitmproxy-ca-cert.pem',
                                content_type='application/x-pem-file')
        response['Cache-Control'] = 'no-store, private'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @action(detail=True, methods=['post'])
    def finish(self, request, pk=None):
        session = self.owned(request, pk)
        return Response(finish_api_capture(session, request.user))

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        session = self.owned(request, pk)
        cancel_api_capture(session, request.user)
        return Response({'status': 'cancelled'})

    def retrieve(self, request, pk=None):
        return Response(session_payload(self.owned(request, pk)))
