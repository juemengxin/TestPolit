import os
from cryptography.fernet import Fernet
from django.db.models import Count
from rest_framework import serializers
from .models import Project, Resource, Asset, Run, Attachment, Membership, Entity
from .access import projects_for, role_for, require_write

class ProjectSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()
    owner_name = serializers.CharField(source='owner.username', read_only=True)
    case_count = serializers.SerializerMethodField()
    class Meta:
        model = Project
        fields = ['id','name','key','description','owner_name','role','case_count','created_at','updated_at']
    def get_role(self, obj): return role_for(self.context['request'].user, obj)
    def get_case_count(self, obj):
        # Project list queries annotate this value to avoid one count query per row.
        if hasattr(obj, 'case_count'):
            return obj.case_count
        return obj.entities.filter(kind='ui_case').count()

class ScopedSerializer(serializers.ModelSerializer):
    def validate_project(self, project):
        if not projects_for(self.context['request'].user).filter(pk=project.pk).exists():
            raise serializers.ValidationError('项目不存在或无权限')
        require_write(self.context['request'].user, project)
        if self.instance and self.instance.project_id != project.id:
            raise serializers.ValidationError('不能迁移记录到其他项目')
        return project
    def validate_kind(self, kind):
        if self.instance and self.instance.kind != kind:
            raise serializers.ValidationError('不能修改资源类型')
        return kind

class ResourceSerializer(ScopedSerializer):
    secret = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=4096)
    has_secret = serializers.SerializerMethodField()
    class Meta:
        model = Resource
        fields = ['id','project','kind','name','description','endpoint','settings','enabled','mode','secret','has_secret','created_at','updated_at']
        read_only_fields = ['mode']
    def get_has_secret(self, obj): return bool(obj.secret_encrypted)
    def validate_endpoint(self, value):
        from urllib.parse import urlsplit
        parts = urlsplit(value)
        if parts.username or parts.password or parts.query or parts.fragment:
            raise serializers.ValidationError('服务地址不能包含账号、密码、查询参数或片段；凭据请使用密钥字段')
        return value
    def validate(self, attrs):
        config = attrs.get('settings', {})
        if not isinstance(config, dict): raise serializers.ValidationError({'settings':'请输入 JSON 对象'})
        # Credentials have a dedicated encrypted write-only field; arbitrary config cannot hold secrets.
        allowed = {'model_name','temperature','instructions','transport','command','timeout','resource_ids','provider_type'}
        if set(config) - allowed: raise serializers.ValidationError({'settings':'仅支持 model_name、temperature、instructions、transport、command、timeout、resource_ids、provider_type；密钥请使用专用输入框'})
        if config.get('provider_type', 'openai_compatible') not in {'openai_compatible', 'h2o_decisions'}:
            raise serializers.ValidationError({'settings':'不支持的模型服务类型'})
        if config.get('provider_type') == 'h2o_decisions' and attrs.get('secret'):
            raise serializers.ValidationError({'secret':'H2O Decisions 当前部署不使用 API Key'})
        project = attrs.get('project', getattr(self.instance, 'project', None))
        ids = config.get('resource_ids', [])
        if not isinstance(ids, list) or any(type(i) is not int for i in ids): raise serializers.ValidationError({'settings':'resource_ids 必须为整数数组'})
        if Resource.objects.filter(project=project, pk__in=ids).count() != len(set(ids)): raise serializers.ValidationError({'settings':'关联资源必须属于同一项目'})
        if 'secret' in attrs:
            value = attrs.pop('secret')
            key = os.getenv('CREDENTIAL_KEY')
            if value:
                if not key: raise serializers.ValidationError({'secret':'服务端未配置 CREDENTIAL_KEY，不能保存密钥'})
                try: attrs['secret_encrypted'] = Fernet(key.encode()).encrypt(value.encode()).decode()
                except (ValueError, TypeError): raise serializers.ValidationError({'secret':'服务端加密配置无效'})
            else: attrs['secret_encrypted'] = ''
        return attrs

class AssetSerializer(ScopedSerializer):
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)
    class Meta:
        model = Asset
        fields = ['id','project','kind','name','description','status','priority','data','created_by_name','created_at','updated_at']
    def validate(self, attrs):
        data = attrs.get('data', getattr(self.instance, 'data', {}))
        kind = attrs.get('kind', getattr(self.instance, 'kind', None))
        project = attrs.get('project', getattr(self.instance, 'project', None))
        if not isinstance(data, dict): raise serializers.ValidationError({'data':'必须为 JSON 对象'})
        data = dict(data)
        attrs['data'] = data
        if data.get('module_id'):
            if (type(data['module_id']) is not int or not Entity.objects.filter(
                    pk=data['module_id'], project=project, kind__in=['module', 'test_case_module']).exists()):
                raise serializers.ValidationError({'data':'模块不存在或不属于当前项目'})
        agent_id = data.get('agent_id')
        if agent_id is not None:
            if type(agent_id) is not int or not Resource.objects.filter(pk=agent_id,project=project,kind='agent').exists():
                raise serializers.ValidationError({'data':'Agent 不存在或不属于当前项目'})
        if kind == 'case':
            steps = data.get('steps', [])
            if not isinstance(steps, list) or len(steps) > 100: raise serializers.ValidationError({'data':'步骤必须为数组，最多 100 步'})
            for step in steps:
                if not isinstance(step, dict) or not isinstance(step.get('action'), str) or not step['action'].strip() or not isinstance(step.get('expected'), str) or not step['expected'].strip():
                    raise serializers.ValidationError({'data':'每个步骤需填写 action 和 expected'})
            if data.get('simulate_result','passed') not in ['passed','failed','skipped']:
                raise serializers.ValidationError({'data':'模拟结果无效'})
            if attrs.get('status', getattr(self.instance,'status','draft')) == 'ready' and not steps:
                raise serializers.ValidationError({'data':'就绪用例至少需要一个步骤'})
        if kind in ['plan','flow','suite']:
            ids = data.get('case_ids', [])
            if not isinstance(ids, list) or any(type(i) is not int for i in ids) or len(ids) > 1000:
                raise serializers.ValidationError({'data':'case_ids 必须为整数数组，最多 1000 条'})
            if Asset.objects.filter(project=project, kind='case', pk__in=ids).count() != len(set(ids)):
                raise serializers.ValidationError({'data':'关联用例不存在或不属于当前项目'})
        if kind == 'plan':
            flow_ids = data.get('flow_ids', [])
            if not isinstance(flow_ids, list) or any(type(i) is not int for i in flow_ids) or len(flow_ids) > 1000:
                raise serializers.ValidationError({'data':'flow_ids 必须为整数数组，最多 1000 条'})
            if len(flow_ids) != len(set(flow_ids)):
                raise serializers.ValidationError({'data':'同一测试流程不能重复添加'})
            ui_flow_ids = data.get('ui_flow_ids', [])
            if not isinstance(ui_flow_ids, list) or any(type(i) is not int for i in ui_flow_ids) or len(ui_flow_ids) > 1000:
                raise serializers.ValidationError({'data':'ui_flow_ids 必须为整数数组，最多 1000 条'})
            if len(ui_flow_ids) != len(set(ui_flow_ids)):
                raise serializers.ValidationError({'data':'同一 UI 测试流程不能重复添加'})
            direct_ui_case_ids = data.get('direct_ui_case_ids', data.get('ui_case_ids', []) if not ui_flow_ids else [])
            if not isinstance(direct_ui_case_ids, list) or any(type(i) is not int for i in direct_ui_case_ids) or len(direct_ui_case_ids) > 1000:
                raise serializers.ValidationError({'data':'direct_ui_case_ids 必须为整数数组，最多 1000 条'})
            if len(direct_ui_case_ids) != len(set(direct_ui_case_ids)):
                raise serializers.ValidationError({'data':'同一 UI 用例不能重复添加'})
            flows = list(Asset.objects.filter(project=project, kind='flow', pk__in=flow_ids))
            if len(flows) != len(flow_ids):
                raise serializers.ValidationError({'data':'关联测试流程不存在或不属于当前项目'})
            flows_by_id = {flow.pk: flow for flow in flows}

            direct_ids = data.get('direct_case_ids', data.get('case_ids', []))
            if not isinstance(direct_ids, list) or any(type(i) is not int for i in direct_ids) or len(direct_ids) > 1000:
                raise serializers.ValidationError({'data':'direct_case_ids 必须为整数数组，最多 1000 条'})
            if Asset.objects.filter(project=project, kind='case', pk__in=direct_ids).count() != len(set(direct_ids)):
                raise serializers.ValidationError({'data':'补充用例不存在或不属于当前项目'})

            has_ui_selection = bool(ui_flow_ids or direct_ui_case_ids)
            if has_ui_selection and (flow_ids or direct_ids):
                raise serializers.ValidationError({'data':'真实 UI 用例不能与模拟测试流程或补充用例混合'})

            ordered_case_ids = []
            flow_snapshots = []
            for flow_id in flow_ids:
                flow = flows_by_id[flow_id]
                flow_case_ids = flow.data.get('case_ids', [])
                if not isinstance(flow_case_ids, list) or any(type(i) is not int for i in flow_case_ids):
                    raise serializers.ValidationError({'data':f'测试流程「{flow.name}」的用例配置无效'})
                if Asset.objects.filter(project=project, kind='case', pk__in=flow_case_ids).count() != len(set(flow_case_ids)):
                    raise serializers.ValidationError({'data':f'测试流程「{flow.name}」包含不存在或不属于当前项目的用例'})
                ordered_case_ids.extend(flow_case_ids)
                flow_snapshots.append({
                    'id': flow.pk,
                    'sourceFlowId': str(flow.pk),
                    'name': flow.name,
                    'priority': flow.priority,
                    'tags': flow.data.get('tags', []) if isinstance(flow.data.get('tags', []), list) else [],
                })
            ordered_case_ids.extend(direct_ids)
            data['direct_case_ids'] = direct_ids
            data['case_ids'] = list(dict.fromkeys(ordered_case_ids))
            data['flow_snapshots'] = flow_snapshots
            data['ui_case_ids'] = []
            data['direct_ui_case_ids'] = direct_ui_case_ids
            data['ui_case_snapshots'] = []
            data['ui_flow_snapshots'] = []
            if has_ui_selection:
                from .models import Entity, Resource
                ui_flows = list(Entity.objects.filter(project=project, kind='ui_flow', pk__in=ui_flow_ids))
                if len(ui_flows) != len(ui_flow_ids):
                    raise serializers.ValidationError({'data':'关联 UI 测试流程不存在或不属于当前项目'})
                ui_flows_by_id = {flow.pk: flow for flow in ui_flows}
                ordered_ui_case_ids = []
                ui_flow_snapshots = []
                platforms = set()

                direct_ui_cases = list(Entity.objects.filter(
                    project=project, kind='ui_case', pk__in=direct_ui_case_ids
                ))
                if len(direct_ui_cases) != len(direct_ui_case_ids):
                    raise serializers.ValidationError({'data':'关联 UI 用例不存在或不属于当前项目'})
                cases_by_id = {case.pk: case for case in direct_ui_cases}

                def validate_ui_case(case, platform):
                    case_platform = case.config.get('platform')
                    if case_platform not in {'app', 'web'} or (platform and case_platform != platform):
                        raise serializers.ValidationError({'data':f'用例「{case.name}」的平台与测试计划不匹配'})
                    if case.config.get('automation_status') == 'needs_mapping':
                        if attrs.get('status', getattr(self.instance, 'status', 'draft')) == 'ready':
                            raise serializers.ValidationError({'data':f'用例「{case.name}」尚未配置为可执行的 {case_platform} 用例'})
                        return case_platform
                    try:
                        from .executors import validate_config
                        validate_config('ui_case', case.config)
                    except ValueError as exc:
                        if attrs.get('status', getattr(self.instance, 'status', 'draft')) == 'ready':
                            raise serializers.ValidationError({'data':{case.name:str(exc)}}) from exc
                    if case.config.get('executor') == 'mobile-mcp' and attrs.get('status', getattr(self.instance, 'status', 'draft')) == 'ready' and not Resource.objects.filter(
                        project=project, pk=case.config.get('mcp_resource_id'), kind='mcp', enabled=True, mode='live'
                    ).exists():
                        raise serializers.ValidationError({'data':'App 用例需关联已启用的 Mobile MCP 服务'})
                    return case_platform

                for case in direct_ui_cases:
                    platforms.add(validate_ui_case(case, None))
                for flow_id in ui_flow_ids:
                    flow = ui_flows_by_id[flow_id]
                    config = flow.config if isinstance(flow.config, dict) else {}
                    platform = config.get('platform')
                    case_ids = config.get('case_ids', [])
                    if config.get('status') != 'ready' or not isinstance(case_ids, list) or not case_ids or any(type(i) is not int for i in case_ids):
                        raise serializers.ValidationError({'data':f'UI 测试流程「{flow.name}」尚未就绪或未关联有效用例'})
                    cases = list(Entity.objects.filter(project=project, kind='ui_case', pk__in=case_ids))
                    if len(cases) != len(set(case_ids)):
                        raise serializers.ValidationError({'data':f'UI 测试流程「{flow.name}」包含不存在或不属于当前项目的用例'})
                    by_id = {case.pk: case for case in cases}
                    for case_id in case_ids:
                        case = by_id[case_id]
                        validate_ui_case(case, platform)
                        cases_by_id[case_id] = case
                    platforms.add(platform)
                    ordered_ui_case_ids.extend(case_ids)
                    ui_flow_snapshots.append({'id':flow.pk,'name':flow.name,'platform':platform,'case_ids':case_ids})
                ordered_ui_case_ids.extend(direct_ui_case_ids)
                if len(platforms) != 1 or not platforms.issubset({'app','web'}):
                    raise serializers.ValidationError({'data':'一个测试计划只能包含同一平台的 App 或 Web 流程'})
                data['ui_case_ids'] = list(dict.fromkeys(ordered_ui_case_ids))
                data['ui_case_snapshots'] = [
                    {'id':case_id,'name':cases_by_id[case_id].name,
                     'platform':cases_by_id[case_id].config.get('platform')}
                    for case_id in data['ui_case_ids']
                ]
                data['ui_flow_snapshots'] = ui_flow_snapshots
                data['inferred_type'] = next(iter(platforms))
                data['case_ids'] = []
                data['flow_snapshots'] = []
            data.setdefault('execution_strategy', 'sequential')
            if data['execution_strategy'] != 'sequential':
                raise serializers.ValidationError({'data':'当前计划执行仅支持按顺序执行'})

            environment_id = data.get('environment_id')
            if environment_id is not None:
                from .models import Entity
                expected_kinds = ['ui_environment'] if has_ui_selection else ['environment', 'ui_environment']
                if type(environment_id) is not int or not Entity.objects.filter(
                        pk=environment_id, project=project, kind__in=expected_kinds).exists():
                    raise serializers.ValidationError({'data':'执行环境不存在或不属于当前项目'})
                environment = Entity.objects.get(pk=environment_id)
                data['environment_key'] = environment.name
            elif attrs.get('status', getattr(self.instance, 'status', 'draft')) == 'ready' and (flow_ids or has_ui_selection):
                raise serializers.ValidationError({'data':'选择执行流程后，请先配置执行环境再将计划设为就绪'})

            if attrs.get('status', getattr(self.instance, 'status', 'draft')) == 'ready':
                if any(flow.status != 'ready' for flow in flows):
                    raise serializers.ValidationError({'data':'计划就绪前，请先将所有关联测试流程设为就绪'})
                if has_ui_selection and ui_flow_ids:
                    ui_flows = list(Entity.objects.filter(project=project, kind='ui_flow', pk__in=ui_flow_ids))
                    if any(flow.config.get('status') != 'ready' for flow in ui_flows):
                        raise serializers.ValidationError({'data':'计划就绪前，请先将所有关联 UI 测试流程设为就绪'})
                if data['case_ids'] and Asset.objects.filter(
                        project=project, kind='case', pk__in=data['case_ids']).exclude(status='ready').exists():
                    raise serializers.ValidationError({'data':'计划就绪前，请先将所有关联用例设为就绪'})
        return attrs

class RunSerializer(serializers.ModelSerializer):
    attachments = serializers.SerializerMethodField()
    def get_attachments(self, obj): return AttachmentSerializer(obj.attachments.all(), many=True).data
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)
    class Meta:
        model = Run
        exclude = ['worker_id','snapshot']
        read_only_fields = [f.name for f in Run._meta.fields]

class AttachmentSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()
    class Meta:
        model = Attachment
        fields = ['id','project','asset','run','case_id','step_index','name','size','created_at','download_url']
        read_only_fields = fields
    def get_download_url(self, obj): return f'/api/attachments/{obj.pk}/download/'

class MembershipSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    class Meta:
        model = Membership
        fields = ['id','username','role']
