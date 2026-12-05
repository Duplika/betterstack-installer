import copy
import json
import re

METRICS = {"node_memory_" + field + "_bytes": name for field, name in {
    "MemTotal": "memory_total_bytes",
    "MemAvailable": "memory_available_bytes",
    "SwapTotal": "memory_swap_total_bytes",
    "SwapFree": "swap_free",
}.items()}

def prepare(config, observer_oom):
    config = copy.deepcopy(config)
    sources = config["sources"]
    transforms = config["transforms"]
    if "proc_memory" not in sources:
        if sources.get("memory_exporter", {}).get("type") == "prometheus_scrape":
            return config
        raise ValueError("No recognized memory source")
    old_source = sources["proc_memory"]
    old_transform = transforms["proc_memory_json"]
    if (old_source.get("type") != "exec"
            or old_source.get("command", [])[:1] != ["/usr/bin/awk"]
            or old_transform.get("inputs") != ["proc_memory"]
            or transforms["host_essential"]["inputs"].count("proc_memory_json") != 1):
        raise ValueError("Unrecognized Vector memory pipeline")
    # OOM already arrives separately on the observer-metrics path. An AWK
    # source with its own enabled OOM path requires a separate migration.
    if not observer_oom:
        raise ValueError("AWK also owns OOM on this host")
    interval = old_source["scheduled"]["exec_interval_secs"]
    host_format = transforms["host_format"]["source"]
    identity = "\n".join(line for line in host_format.splitlines()
                         if re.match(r"^\.tags\.(host|server_ip) = ", line))
    if len(identity.splitlines()) != 2:
        raise ValueError("Unrecognized host identity labels")
    del sources["proc_memory"]
    del transforms["proc_memory_json"]
    sources["memory_exporter"] = {
        "type": "prometheus_scrape",
        "endpoints": ["http://127.0.0.1:9100/metrics"],
        "query": {"collect[]": ["meminfo"]},
        "scrape_interval_secs": interval, "scrape_timeout_secs": min(5, interval),
    }
    transforms["memory_exporter_log"] = {
        "type": "metric_to_log", "inputs": ["memory_exporter"],
    }
    transforms["memory_exporter_filter"] = {
        "type": "filter", "inputs": ["memory_exporter_log"],
        "condition": "includes(" + json.dumps(list(METRICS)) + ", .name)",
    }
    transforms["memory_exporter_fields"] = {
        "type": "remap", "inputs": ["memory_exporter_filter"], "drop_on_error": True,
        "source": "sample_at = .timestamp\nvalue = to_float!(.gauge.value)\n"
                  "names = " + json.dumps(METRICS) + "\n"
                  "key = string!(get!(names, [string!(.name)]))\n"
                  ". = set!({\"sample_at\": sample_at}, [key], value)",
    }
    transforms["memory_exporter_sample"] = {
        "type": "reduce", "inputs": ["memory_exporter_fields"],
        "group_by": ["sample_at"], "expire_after_ms": 750, "flush_period_ms": 250,
        "merge_strategies": {name: "retain" for name in METRICS.values()},
    }
    transforms["memory_exporter_format"] = {
        "type": "remap", "inputs": ["memory_exporter_sample"], "drop_on_error": True,
        "source": identity + """
dt = .sample_at
tags = .tags
values = {
  "memory_total_bytes": .memory_total_bytes,
  "memory_available_bytes": .memory_available_bytes,
  "memory_swap_total_bytes": .memory_swap_total_bytes
}
if is_float(.memory_swap_total_bytes) && is_float(.swap_free) {
  used = float!(.memory_swap_total_bytes) - float!(.swap_free)
  values.memory_swap_used_bytes = if used >= 0.0 { used } else { 0.0 }
}
if length(values) == 4 && is_float(.memory_total_bytes) && is_float(.memory_available_bytes) {
  log("duplika_exporter_memory_sample host=" + string!(tags.host) +
      " ip=" + string!(tags.server_ip) + " oom=false", level: "info", rate_limit_secs: 300)
}
. = []
for_each(values) -> |name, value| {
  if is_float(value) {
    . = push(., {"dt": dt, "name": name, "gauge": {"value": value}, "tags": tags})
  }
}
""",
    }
    transforms["host_essential"]["inputs"] = [
        "memory_exporter_format" if name == "proc_memory_json" else name
        for name in transforms["host_essential"]["inputs"]
    ]
    # Production config can include native unit tests for the retired transforms.
    if "tests" in config:
        config["tests"] = [
            test for test in config["tests"]
            if not any(node.get(key) in ("proc_memory", "proc_memory_json")
                       for field, key in (("inputs", "insert_at"), ("outputs", "extract_from"))
                       for node in test.get(field, []))
        ]
    return config

