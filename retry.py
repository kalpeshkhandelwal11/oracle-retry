"""Keep trying to create the free Oracle Arm server until capacity frees up.

Reads credentials from environment variables (GitHub Actions secrets).
Prints only status lines: no keys, IDs or IP addresses in the public log.
"""
import os
import sys
import time

import oci
import requests

NAME = "photo-server"
SHAPE = "VM.Standard.A1.Flex"
SIZES = [(2, 12), (1, 6)]  # (OCPUs, GB RAM): bigger first, then smaller
BOOT_GB = 150
RUN_MINUTES = int(os.environ.get("RUN_MINUTES", "25"))
WAIT_SECONDS = 60

config = {
    "user": os.environ["OCI_USER"],
    "tenancy": os.environ["OCI_TENANCY"],
    "fingerprint": os.environ["OCI_FINGERPRINT"],
    "key_content": os.environ["OCI_PRIVATE_KEY"],
    "region": os.environ.get("OCI_REGION", "ap-mumbai-1"),
}
oci.config.validate_config(config)
COMP = config["tenancy"]
SSH_KEY = os.environ["SSH_PUBLIC_KEY"].strip()

compute = oci.core.ComputeClient(config)
net = oci.core.VirtualNetworkClient(config)
identity = oci.identity.IdentityClient(config)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def existing_instance():
    for inst in compute.list_instances(COMP, display_name=NAME).data:
        if inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst
    return None


def public_subnet():
    """Find or create a VCN with internet access and ports 22/80/443 open."""
    vcns = [v for v in net.list_vcns(COMP, display_name="photo-vcn").data
            if v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
    else:
        log("Creating network photo-vcn")
        vcn = net.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=COMP, display_name="photo-vcn",
            cidr_blocks=["10.0.0.0/16"], dns_label="photovcn")).data
        oci.wait_until(net, net.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")
        igw = net.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=COMP, vcn_id=vcn.id, is_enabled=True,
            display_name="photo-igw")).data
        oci.wait_until(net, net.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE")
        net.update_route_table(vcn.default_route_table_id, oci.core.models.UpdateRouteTableDetails(
            route_rules=[oci.core.models.RouteRule(
                destination="0.0.0.0/0", destination_type="CIDR_BLOCK",
                network_entity_id=igw.id)]))
        sl = net.get_security_list(vcn.default_security_list_id).data
        rules = list(sl.ingress_security_rules)
        for port in (80, 443):
            rules.append(oci.core.models.IngressSecurityRule(
                protocol="6", source="0.0.0.0/0",
                tcp_options=oci.core.models.TcpOptions(
                    destination_port_range=oci.core.models.PortRange(min=port, max=port))))
        net.update_security_list(sl.id, oci.core.models.UpdateSecurityListDetails(
            ingress_security_rules=rules, egress_security_rules=sl.egress_security_rules))
    subnets = [s for s in net.list_subnets(COMP, vcn_id=vcn.id).data
               if s.lifecycle_state == "AVAILABLE"]
    if subnets:
        return subnets[0].id
    log("Creating public subnet")
    sub = net.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=COMP, vcn_id=vcn.id, cidr_block="10.0.0.0/24",
        display_name="photo-subnet", dns_label="photosub",
        prohibit_public_ip_on_vnic=False)).data
    oci.wait_until(net, net.get_subnet(sub.id), "lifecycle_state", "AVAILABLE")
    return sub.id


def ubuntu_image():
    images = compute.list_images(
        COMP, operating_system="Canonical Ubuntu", operating_system_version="24.04",
        shape=SHAPE, sort_by="TIMECREATED", sort_order="DESC").data
    images = [i for i in images if "Minimal" not in i.display_name]
    return images[0].id


def launch(ad, subnet_id, image_id, ocpus, mem):
    return compute.launch_instance(oci.core.models.LaunchInstanceDetails(
        compartment_id=COMP, availability_domain=ad, display_name=NAME, shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id, boot_volume_size_in_gbs=BOOT_GB),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": SSH_KEY})).data


def public_ip(inst):
    for att in compute.list_vnic_attachments(COMP, instance_id=inst.id).data:
        vnic = net.get_vnic(att.vnic_id).data
        if vnic.public_ip:
            return vnic.public_ip
    return "unknown"


def notify_and_stop(inst):
    """Open a GitHub issue (GitHub emails the repo owner) and disable this workflow."""
    inst = oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state",
                          "RUNNING", max_wait_seconds=900).data
    ip = public_ip(inst)
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if repo and token:
        h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        requests.post(f"https://api.github.com/repos/{repo}/issues", headers=h, json={
            "title": "Oracle server created",
            "body": f"photo-server is running.\n\nShape: {inst.shape_config.ocpus:g} OCPU, "
                    f"{inst.shape_config.memory_in_gbs:g} GB\n\nPublic IP: {ip}\n\n"
                    "Delete the Oracle API key used by this repo now (Profile > Tokens and keys)."
        }, timeout=30)
        requests.put(f"https://api.github.com/repos/{repo}/actions/workflows/retry.yml/disable",
                     headers=h, timeout=30)
    log("Server is RUNNING. Details are in a new GitHub issue. Retry workflow disabled.")


def main():
    inst = existing_instance()
    if inst:
        log(f"{NAME} already exists ({inst.lifecycle_state}).")
        notify_and_stop(inst)
        return
    ad = identity.list_availability_domains(COMP).data[0].name
    subnet_id = public_subnet()
    image_id = ubuntu_image()
    deadline = time.time() + RUN_MINUTES * 60
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        for ocpus, mem in SIZES:
            try:
                inst = launch(ad, subnet_id, image_id, ocpus, mem)
                log(f"Created with {ocpus} OCPU / {mem} GB on attempt {attempt}.")
                notify_and_stop(inst)
                return
            except oci.exceptions.ServiceError as e:
                if e.status == 429:
                    log("Rate limited; backing off.")
                    time.sleep(WAIT_SECONDS * 3)
                    break
                if "capacity" in (e.message or "").lower():
                    log(f"Attempt {attempt}: no capacity for {ocpus} OCPU / {mem} GB.")
                    time.sleep(3)
                    continue
                log(f"Unexpected error {e.status} {e.code}: {e.message}")
                sys.exit(1)
        time.sleep(WAIT_SECONDS)
    log("No capacity this run; the next scheduled run will keep trying.")


if __name__ == "__main__":
    main()
