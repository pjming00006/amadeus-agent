{#
  The providers whose turns run on the model gateway (provider.sh: USES_MODEL_GATEWAY=1): their model usage
  comes from the gateway's model_call events, not the CLI's own counts. tests/test_trace_analytics.py checks
  this list against host/providers.
#}
{% macro gateway_providers() %}('local', 'deepseek'){% endmacro %}
