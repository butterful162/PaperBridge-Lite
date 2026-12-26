"""C40 workload arithmetic shared with the isolated, no-dispatch preflight."""
from api_backend import plan_batches
from api_budget import paid
from api_price import charge


def workloads(record, plan, cfg, policy, price, pending, quality, *, adaptive, unit_mode, extra=False):
    shapes_by_stage = []
    if adaptive:
        from api_paid import groups
        names = dict(zip(plan["keys"],plan["logical"],strict=True))
        for _,part in groups(plan,pending,quality):
            sizes, = plan_batches(record,cfg,policy,groups_override=[[names[k] for k in part]],unit_mode=unit_mode)
            for phase in ("drafts","reviewed"):
                if part[0] in pending[phase]:
                    retry_only = (not unit_mode and paid(quality) and part==quality["keys"]
                                  and quality["stage"]=="repair_"+phase)
                    shapes_by_stage.append((sizes[phase],sizes["repair_"+phase],len(part),retry_only))

    def estimate(repair):
        if adaptive:
            lengths = []
            for primary,fix,size,retry_only in shapes_by_stage:
                if retry_only:
                    lengths.append(fix)
                else:
                    lengths.append(primary)
                    if repair:
                        # Full-shape allowance for each possible smaller retry and its repair.
                        if unit_mode:
                            lengths.extend([fix]*size)
                            lengths.extend([primary]*min(size,2))
                        else:
                            lengths.append(fix)
                            lengths.extend([primary,fix]*min(size,2))
            return dict(requests=len(lengths),input_tokens=sum(lengths),output_tokens=len(lengths)*cfg["output_limit"],
                        cost_micros=sum(charge(price,n,cfg["output_limit"])[2] for n in lengths))
        if extra:
            count,tokens,micros = quality["reserve"]
            return dict(requests=count,input_tokens=tokens-cfg["output_limit"],
                        output_tokens=cfg["output_limit"],cost_micros=micros)
        if paid(quality) and "primary" in quality:
            q = quality
            # The missing repair replaces both estimated slots for this phase.
            skip = (plan["batches"][q["batch"]-1],q["stage"].removeprefix("repair_"))
        else:
            skip = None
        shapes = [length for batch,sizes in zip(plan["batches"],plan["estimated_request_bytes"],strict=True)
                  for stage,length in sizes.items() if (repair or not stage.startswith("repair_"))
                  and (batch,stage.removeprefix("repair_"))!=skip
                  and set(batch).intersection(pending[stage.removeprefix("repair_")])]
        if skip and set(skip[0]).intersection(pending[skip[1]]):
            shapes.append(q["reserve"][1]-cfg["output_limit"])
        cost = sum(charge(price,length,cfg["output_limit"])[2] for length in shapes)
        return dict(requests=len(shapes),input_tokens=sum(shapes),output_tokens=len(shapes)*cfg["output_limit"],
                    cost_micros=cost)
    return estimate(False),estimate(not plan.get("first_sample",False))
