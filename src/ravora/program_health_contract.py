"""Public numeric observation shared by the Dell exporter and the Pi collector."""
import json
import math

MAX_AGE = 60
NUM = {'type': 'number', 'minimum': 0, 'maximum': 10**12}
COUNT = {**NUM, 'type': 'integer'}
STAMP = {'anyOf': [NUM, {'type': 'null'}]}


def record(**fields):
    return {'type': 'object', 'properties': fields, 'required': list(fields), 'additionalProperties': False}


def optional(schema):
    return {'anyOf': [schema, {'type': 'null'}]}


HEALTH_SCHEMA = record(
    version={'const': 1}, observed_at=NUM, slot=STAMP,
    budget=optional(record(month={'type': 'string', 'pattern': r'^\d{4}-(0[1-9]|1[0-2])$'},
                           limit_usd=NUM, reserved_usd=NUM, remaining_usd=NUM, request_usd=NUM,
                           can_fetch={'type': 'boolean'})),
    x=optional(record(region={'enum': ['JP', 'US', 'WORLD']}, denials=COUNT,
                      last_outcome={'enum': ['unobserved','ok','budget','no_credentials','pending',
                                              'cancelled_before_send','rate_limit','error']},
                      last_denied_at=STAMP, restored_at=STAMP, last_success_at=STAMP)),
    reading=optional(record(state={'enum': ['unobserved','clear','retrying','stalled','recovered','moved_on','failed','waiting','overdue','interrupted']},
                            timeouts=COUNT, episodes=COUNT, repeat_count=COUNT,
                            detected_at=STAMP, recovered_at=STAMP)))


# An in-flight publication from a previous build can omit these counters.
for field, counter in (('budget','reserved_requests'), ('x','successes')):
    HEALTH_SCHEMA['properties'][field]['anyOf'][0]['properties'][counter] = COUNT


READING_FIELDS = HEALTH_SCHEMA['properties']['reading']['anyOf'][0]['properties']
READING_FIELDS.update(last_played_at=STAMP,last_sentence=optional(COUNT),failures=COUNT)
SOURCE = record(attempts=COUNT,successes=COUNT,last_success_at=STAMP,
                last_outcome=HEALTH_SCHEMA['properties']['x']['anyOf'][0]['properties']['last_outcome'])
SLOT = record(slot=NUM,language={'enum':['ja','en']},goal=optional(COUNT),
              started_topics=optional(COUNT),completed_topics=optional(COUNT),
              reading_seconds=STAMP,ray_seconds=STAMP,timing_basis={'enum':['clip_frames','turn_span','unobserved']},
              end_reason={'enum':['ray_topic_complete','scheduled_end','operator_stop','failed','other','unobserved','running']},
              sources=record(x=SOURCE,google_news=SOURCE,google_trends=SOURCE))
HEALTH_SCHEMA['properties']['slots'] = {'type':'array','maxItems':10,'items':SLOT}


def fresh(value, now):
    at = value['observed_at']
    return type(at) in (float, int) and math.isfinite(at) and now - MAX_AGE <= at <= now + 2


def read_snapshot(path, now):
    from jsonschema import Draft7Validator
    try:
        with path.open('rb') as src:
            raw = src.read(16385)
        if len(raw) > 16384:
            return None
        value = json.loads(raw)
        if fresh(value, now) and Draft7Validator(HEALTH_SCHEMA).is_valid(value):
            json.dumps(value, allow_nan=False)
            return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None
