"""Minimal Intel AMT WS-Management client for unattended NUC boot cycles.

It forces a one-time PXE boot and power-cycles the host, so each timing run
is a cold boot that skips the firmware boot menu. Uses HTTP digest auth on
port 16992. The password comes from the caller and is never stored.
"""

import re
import urllib.error
import urllib.request
import uuid

CIM = "http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2"
ANONYMOUS = "http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous"
BOOT_CONFIG = "Intel(r) AMT: Boot Configuration 0"
FORCE_PXE = "Intel(r) AMT: Force PXE Boot"
POWER_ON = 2
POWER_CYCLE_OFF_SOFT = 5  # off, then on: a cold start


def selectors(values):
    items = "".join(f'<w:Selector Name="{name}">{value}</w:Selector>' for name, value in values.items())
    return f"<w:SelectorSet>{items}</w:SelectorSet>"


def reference(resource, values):
    return (f"<a:Address>{ANONYMOUS}</a:Address><a:ReferenceParameters>"
            f"<w:ResourceURI>{resource}</w:ResourceURI>{selectors(values)}</a:ReferenceParameters>")


class AmtError(RuntimeError):
    pass


class Amt:
    def __init__(self, host, user, password, port=16992):
        self.url = f"http://{host}:{port}/wsman"
        passwords = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        passwords.add_password(None, self.url, user, password)
        self.opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(passwords))

    def invoke(self, cim_class, method, keys, body):
        resource = f"{CIM}/{cim_class}"
        envelope = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<Envelope xmlns="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
            'xmlns:w="http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd"><Header>'
            f"<a:Action>{resource}/{method}</a:Action><a:To>/wsman</a:To>"
            f"<w:ResourceURI>{resource}</w:ResourceURI><a:MessageID>uuid:{uuid.uuid4()}</a:MessageID>"
            f"<a:ReplyTo><a:Address>{ANONYMOUS}</a:Address></a:ReplyTo>"
            f"<w:OperationTimeout>PT60S</w:OperationTimeout>{selectors(keys)}</Header>"
            f'<Body><r:{method}_INPUT xmlns:r="{resource}">{body}</r:{method}_INPUT></Body></Envelope>'
        )
        request = urllib.request.Request(
            self.url, data=envelope.encode(), headers={"Content-Type": "application/soap+xml;charset=UTF-8"})
        try:
            with self.opener.open(request, timeout=30) as response:
                reply = response.read().decode(errors="replace")
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")
            fault = re.search(r"<[\w:]*Text[^>]*>([^<]+)<", detail)
            raise AmtError(f"{cim_class}.{method}: HTTP {error.code} {fault[1] if fault else ''}".strip()) from None
        code = re.search(r"<[\w:]*ReturnValue>(\d+)<", reply)
        if not code:
            raise AmtError(f"{cim_class}.{method}: no ReturnValue in reply")
        return int(code[1])

    def force_pxe_next_boot(self):
        """Select the one-time Force PXE source and make it the next boot."""
        configuration = reference(f"{CIM}/CIM_BootConfigSetting", {"InstanceID": BOOT_CONFIG})
        status = self.invoke("CIM_BootService", "SetBootConfigRole", {
            "CreationClassName": "CIM_BootService", "Name": "Intel(r) AMT Boot Service",
            "SystemCreationClassName": "CIM_ComputerSystem", "SystemName": "Intel(r) AMT",
        }, f"<r:BootConfigSetting>{configuration}</r:BootConfigSetting><r:Role>1</r:Role>")
        if status:
            raise AmtError(f"SetBootConfigRole returned {status}")
        source = reference(f"{CIM}/CIM_BootSourceSetting", {"InstanceID": FORCE_PXE})
        status = self.invoke("CIM_BootConfigSetting", "ChangeBootOrder", {"InstanceID": BOOT_CONFIG},
                             f"<r:Source>{source}</r:Source>")
        if status:
            raise AmtError(f"ChangeBootOrder(Force PXE) returned {status}")

    def request_power_state(self, state):
        system = reference(f"{CIM}/CIM_ComputerSystem",
                           {"CreationClassName": "CIM_ComputerSystem", "Name": "ManagedSystem"})
        return self.invoke("CIM_PowerManagementService", "RequestPowerStateChange", {
            "CreationClassName": "CIM_PowerManagementService", "Name": "Intel(r) AMT Power Management Service",
            "SystemCreationClassName": "CIM_ComputerSystem", "SystemName": "Intel(r) AMT",
        }, f"<r:PowerState>{state}</r:PowerState><r:ManagedElement>{system}</r:ManagedElement>")

    def cold_boot(self):
        """Power-cycle a running host, or power on a host that is off."""
        status = self.request_power_state(POWER_CYCLE_OFF_SOFT)
        if status == 0:
            return "power cycle"
        if self.request_power_state(POWER_ON) == 0:
            return "power on"
        raise AmtError(f"RequestPowerStateChange returned {status} for power cycle and failed to power on")
