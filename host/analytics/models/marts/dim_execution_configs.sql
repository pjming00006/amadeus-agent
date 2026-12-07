-- One immutable metadata snapshot per configuration ID. Source and clamp reasons belong to the attempt.
select execution_config_id,
       any_value(destination_id) as destination_id,
       any_value(provider) as provider,
       any_value(account) as account,
       any_value(execution ->> 'model_alias') as model_alias,
       any_value(execution -> 'effective') as effective
from {{ ref('stg_turns') }}
where regexp_full_match(execution_config_id, 'v1_[0-9a-f]{64}') and execution is not null
group by execution_config_id
