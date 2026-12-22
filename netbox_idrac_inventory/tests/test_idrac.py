# Unit tests for the iDRAC sync engine.
#
# These tests inject a fake client object into sync_server() so no live
# iDRAC is required.  They verify:
#   1. DellServer scalar fields are updated from system-info.
#   2. Components are created for each hardware category.
#   3. A second sync with a component removed deletes the orphaned row.
#
# The sync_server() signature is:
#   sync_server(server, *, client=None, logger=None) -> dict
#
# The fake client mirrors the interface the real IdracClient exposes.

import logging
from unittest.mock import MagicMock, patch

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.test import TestCase

from netbox_idrac_inventory.choices import ComponentTypeChoices, SyncStatusChoices
from netbox_idrac_inventory.models import DellComponent, DellServer

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_server(name: str = "sync-test-01", idrac: str = "10.0.1.1") -> DellServer:
    site, _ = Site.objects.get_or_create(name="Sync Test Site", slug="sync-test-site")
    mfr, _ = Manufacturer.objects.get_or_create(name="Dell EMC", slug="dell-emc")
    dt, _ = DeviceType.objects.get_or_create(
        manufacturer=mfr, model="PowerEdge R640", slug="poweredge-r640"
    )
    role, _ = DeviceRole.objects.get_or_create(name="Compute", slug="compute")
    device = Device.objects.create(name=name, site=site, device_type=dt, role=role)
    return DellServer.objects.create(device=device, idrac_address=idrac)


def _make_fake_client(
    *,
    processors=None,
    memory=None,
    storage_controllers=None,
    drives=None,
    power_supplies=None,
    network_adapters=None,
    firmware=None,
):
    """Build a fake IdracClient with canned responses for all methods."""

    client = MagicMock()

    # Network adapters default to empty so component-focused tests don't also
    # create Modules/Interfaces; the dedicated test passes explicit data.
    client.get_network_adapters.return_value = (
        network_adapters if network_adapters is not None else []
    )
    # No iDRAC management interface by default (empty dict -> skipped).
    client.get_idrac_network.return_value = {}
    # No PCIe device list by default.
    client.get_pcie_devices.return_value = []
    # No UpdateService firmware inventory by default.
    client.get_firmware_inventory.return_value = (
        firmware if firmware is not None else []
    )

    # The real IdracClient returns NORMALIZED snake_case dicts (not raw
    # Redfish JSON), so the fakes must match that contract — see
    # netbox_idrac_inventory/idrac/client.py.

    # System-level info. "health" carries the raw Redfish value.
    client.get_system_info.return_value = {
        "service_tag": "ABCDE12",
        "model": "PowerEdge R640",
        "manufacturer": "Dell Inc.",
        "bios_version": "2.14.2",
        "power_state": "On",
        "host_name": "node-01",
        "health": "OK",
    }

    # iDRAC firmware: the real client returns a plain string.
    client.get_idrac_firmware.return_value = "5.10.30.00"

    # Hardware sub-collections
    client.get_processors.return_value = processors if processors is not None else [
        {
            "name": "CPU.Socket.1",
            "manufacturer": "Intel",
            "model": "Xeon Gold 6226R",
            "serial": "SN-CPU-1",
            "total_cores": 16,
            "total_threads": 32,
            "max_speed_mhz": 3900,
            "health": "OK",
        }
    ]
    client.get_memory.return_value = memory if memory is not None else [
        {
            "name": "DIMM.Slot.A1",
            "manufacturer": "Samsung",
            "model": "M393A4K40CB2-CVF",
            "part_number": "M393A4K40CB2-CVF",
            "serial": "SN-DIMM-1",
            "capacity_bytes": 34359738368,
            "speed_mhz": 2933,
            "memory_device_type": "DDR4",
        }
    ]
    client.get_storage_controllers.return_value = (
        storage_controllers
        if storage_controllers is not None
        else [
            {
                "name": "RAID.Integrated.1-1",
                "manufacturer": "DELL",
                "model": "PERC H730P Mini",
                "firmware": "25.5.0.0018",
                "serial": "",
            }
        ]
    )
    client.get_drives.return_value = drives if drives is not None else [
        {
            "name": "Disk.Bay.0:Enclosure.Internal.0-1:RAID.Integrated.1-1",
            "manufacturer": "SEAGATE",
            "model": "ST1200MM0129",
            "serial": "SN-DISK-1",
            "part_number": "PN-DISK-1",
            "capacity_bytes": 1200000000000,
            "media_type": "HDD",
            "protocol": "SAS",
        }
    ]
    client.get_power_supplies.return_value = (
        power_supplies
        if power_supplies is not None
        else [
            {
                "name": "PSU.Slot.1",
                "manufacturer": "DELL",
                "model": "PWR SPLY 750W",
                "serial": "SN-PSU-1",
                "part_number": "PN-PSU-1",
                "power_capacity_watts": 750,
                "firmware": "00.0D.53",
            }
        ]
    )

    return client


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class SyncServerFieldsTest(TestCase):
    """sync_server() updates DellServer scalar fields from iDRAC system info."""

    def test_fields_updated(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server()
        fake = _make_fake_client()
        sync_server(server, client=fake, logger=logging.getLogger("test"))

        server.refresh_from_db()
        self.assertEqual(server.service_tag, "ABCDE12")
        self.assertEqual(server.model, "PowerEdge R640")
        self.assertEqual(server.bios_version, "2.14.2")
        self.assertEqual(server.idrac_firmware, "5.10.30.00")
        self.assertEqual(server.sync_status, SyncStatusChoices.STATUS_SYNCED)
        self.assertIsNotNone(server.last_synced)

    def test_returns_dict(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="sync-test-ret")
        fake = _make_fake_client()
        result = sync_server(server, client=fake)
        self.assertIsInstance(result, dict)


class SyncServerComponentCreationTest(TestCase):
    """Components are created for each hardware category returned by the client."""

    def test_components_created(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="sync-comp-01")
        fake = _make_fake_client()
        sync_server(server, client=fake)

        # 1 CPU, 1 DIMM, 1 controller, 1 disk, 1 PSU. NICs are NOT components
        # anymore (modelled as Modules/Interfaces), so no 'nic' rows here.
        comps = DellComponent.objects.filter(server=server)
        self.assertGreaterEqual(comps.count(), 5)
        self.assertEqual(
            comps.filter(component_type=ComponentTypeChoices.TYPE_NIC).count(),
            0,
        )

        cpu = comps.filter(component_type=ComponentTypeChoices.TYPE_CPU).first()
        self.assertIsNotNone(cpu)
        self.assertEqual(cpu.name, "CPU.Socket.1")

        disk = comps.filter(component_type=ComponentTypeChoices.TYPE_DISK).first()
        self.assertIsNotNone(disk)
        self.assertEqual(disk.capacity_bytes, 1200000000000)


class SyncServerReconcileTest(TestCase):
    """A second sync with fewer components removes the orphaned rows."""

    def test_removed_component_deleted(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="sync-recon-01")

        # First sync — two drives
        fake_v1 = _make_fake_client(
            drives=[
                {
                    "name": "Disk.Bay.0:Enclosure.Internal.0-1:RAID.Integrated.1-1",
                    "manufacturer": "SEAGATE",
                    "model": "ST1200MM0129",
                    "serial": "SN-D1",
                    "capacity_bytes": 1_200_000_000_000,
                },
                {
                    "name": "Disk.Bay.1:Enclosure.Internal.0-1:RAID.Integrated.1-1",
                    "manufacturer": "SEAGATE",
                    "model": "ST1200MM0129",
                    "serial": "SN-D2",
                    "capacity_bytes": 1_200_000_000_000,
                },
            ]
        )
        sync_server(server, client=fake_v1)

        disk_count_after_first = DellComponent.objects.filter(
            server=server, component_type=ComponentTypeChoices.TYPE_DISK
        ).count()
        self.assertEqual(disk_count_after_first, 2)

        # Second sync — only one drive (Bay.0 removed)
        fake_v2 = _make_fake_client(
            drives=[
                {
                    "name": "Disk.Bay.1:Enclosure.Internal.0-1:RAID.Integrated.1-1",
                    "manufacturer": "SEAGATE",
                    "model": "ST1200MM0129",
                    "serial": "SN-D2",
                    "capacity_bytes": 1_200_000_000_000,
                },
            ]
        )
        sync_server(server, client=fake_v2)

        disk_count_after_second = DellComponent.objects.filter(
            server=server, component_type=ComponentTypeChoices.TYPE_DISK
        ).count()
        self.assertEqual(disk_count_after_second, 1)

        remaining = DellComponent.objects.get(
            server=server, component_type=ComponentTypeChoices.TYPE_DISK
        )
        self.assertEqual(remaining.name, "Disk.Bay.1:Enclosure.Internal.0-1:RAID.Integrated.1-1")


class SyncServerIdempotentTest(TestCase):
    """Running sync twice with the same data must not duplicate components."""

    def test_idempotent(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="sync-idem-01")
        fake = _make_fake_client()

        sync_server(server, client=fake)
        count_after_first = DellComponent.objects.filter(server=server).count()

        sync_server(server, client=fake)
        count_after_second = DellComponent.objects.filter(server=server).count()

        self.assertEqual(count_after_first, count_after_second)


class SyncServerDeviceTypeTest(TestCase):
    """Sync replaces the placeholder device type with the iDRAC model."""

    def test_device_type_set_from_model(self):
        from dcim.models import DeviceType, Manufacturer

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="dtype-01")
        # Start from a placeholder type different from the reported model.
        mfr, _ = Manufacturer.objects.get_or_create(name="Dell", slug="dell")
        placeholder, _ = DeviceType.objects.get_or_create(
            manufacturer=mfr, model="Unknown", slug="dell-unknown")
        server.device.device_type = placeholder
        server.device.save()

        # The fake client reports model "PowerEdge R640".
        sync_server(server, client=_make_fake_client())

        server.device.refresh_from_db()
        self.assertEqual(server.device.device_type.model, "PowerEdge R640")


class SyncHealthTest(TestCase):
    """Redfish health is mapped onto the server and its components."""

    def test_health_mapped(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="health-01")
        fake = _make_fake_client(
            power_supplies=[{
                "name": "PSU.Slot.2", "manufacturer": "DELL",
                "model": "PWR", "serial": "SN-PSU-2", "health": "Critical",
            }],
        )
        fake.get_system_info.return_value = {
            **fake.get_system_info.return_value, "health": "Critical",
        }
        sync_server(server, client=fake)

        server.refresh_from_db()
        self.assertEqual(server.health, "critical")
        cpu = server.components.get(component_type=ComponentTypeChoices.TYPE_CPU)
        self.assertEqual(cpu.health, "ok")
        psu = server.components.get(component_type=ComponentTypeChoices.TYPE_PSU)
        self.assertEqual(psu.health, "critical")


class SyncIdracManagementTest(TestCase):
    """The iDRAC's own NIC becomes a mgmt interface + the device's OOB IP."""

    def test_idrac_interface_and_oob_ip(self):
        from dcim.models import Interface

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="oob-01")
        fake = _make_fake_client()
        fake.get_idrac_network.return_value = {
            "ipv4": "10.20.30.40",
            "prefix_length": 24,
            "gateway": "10.20.30.1",
            "mac_address": "AA:BB:CC:00:11:22",
            "hostname": "oob-01",
            "fqdn": "oob-01.ipmi.example.com",
            "speed_mbps": 1000,
        }
        sync_server(server, client=fake)

        device = server.device
        iface = Interface.objects.get(device=device, name="iDRAC")
        self.assertTrue(iface.mgmt_only)
        self.assertEqual(
            iface.primary_mac_address.mac_address, "AA:BB:CC:00:11:22"
        )
        device.refresh_from_db()
        self.assertEqual(str(device.oob_ip.address), "10.20.30.40/24")

    def test_preexisting_management_interface_matched_by_mac_is_reused(self):
        """
        A device onboarded before this plugin, or whose device type template
        names the iDRAC port something other than "iDRAC" (e.g. "iDRAC9",
        "iDRAC9 1"), may already have a mgmt interface with the real-world
        MAC and IP recorded. Syncing must adopt that interface (matched by
        its already-recorded MAC) in place, instead of creating a second
        "iDRAC"-named interface with a duplicate IP address — which NetBox
        rejects outright, since IP addresses are globally unique.
        """
        from dcim.models import Interface, MACAddress
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import IPAddress

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="oob-preexisting-01")
        device = server.device

        iface_ct = ContentType.objects.get_for_model(Interface)
        old_iface = Interface.objects.create(
            device=device, name="iDRAC9 1", mgmt_only=True
        )
        macobj = MACAddress.objects.create(
            mac_address="AA:BB:CC:00:11:22",
            assigned_object_type=iface_ct,
            assigned_object_id=old_iface.pk,
        )
        old_iface.primary_mac_address = macobj
        old_iface.save()
        old_ip = IPAddress.objects.create(
            address="10.20.30.40/24",
            assigned_object_type=iface_ct,
            assigned_object_id=old_iface.pk,
        )

        fake = _make_fake_client()
        fake.get_idrac_network.return_value = {
            "ipv4": "10.20.30.40",
            "prefix_length": 24,
            "gateway": "10.20.30.1",
            "mac_address": "AA:BB:CC:00:11:22",
            "hostname": "oob-preexisting-01",
            "fqdn": "oob-preexisting-01.ipmi.example.com",
            "speed_mbps": 1000,
        }
        sync_server(server, client=fake)

        # No duplicate: the pre-existing "iDRAC9 1" interface was reused
        # as-is (not renamed to "iDRAC"), and its existing IP address was
        # reused rather than duplicated.
        self.assertEqual(Interface.objects.filter(device=device).count(), 1)
        old_iface.refresh_from_db()
        self.assertEqual(old_iface.name, "iDRAC9 1")
        self.assertEqual(
            IPAddress.objects.filter(
                assigned_object_type=iface_ct, assigned_object_id=old_iface.pk
            ).count(),
            1,
        )
        device.refresh_from_db()
        self.assertEqual(device.oob_ip_id, old_ip.pk)

    def test_empty_idrac_leftover_is_removed(self):
        """
        A device whose real mgmt interface is named something else, plus an
        empty "iDRAC" interface a pre-MAC-matching sync created, must end up
        with just the real one — the empty leftover is dropped.
        """
        from dcim.models import Interface, MACAddress
        from django.contrib.contenttypes.models import ContentType

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="oob-leftover-01")
        device = server.device
        iface_ct = ContentType.objects.get_for_model(Interface)

        real = Interface.objects.create(
            device=device, name="iDRAC9 1", mgmt_only=True
        )
        MACAddress.objects.create(
            mac_address="AA:BB:CC:00:11:22",
            assigned_object_type=iface_ct,
            assigned_object_id=real.pk,
        )
        leftover = Interface.objects.create(
            device=device, name="iDRAC", mgmt_only=True
        )

        fake = _make_fake_client()
        fake.get_idrac_network.return_value = {
            "ipv4": "10.20.30.40",
            "prefix_length": 24,
            "mac_address": "AA:BB:CC:00:11:22",
            "fqdn": "oob-leftover-01.ipmi.example.com",
            "speed_mbps": 1000,
        }
        sync_server(server, client=fake)

        self.assertFalse(Interface.objects.filter(pk=leftover.pk).exists())
        self.assertEqual(Interface.objects.filter(device=device).count(), 1)

    def test_address_is_not_duplicated_onto_a_second_interface(self):
        """
        The address must not be recorded twice on the same device: a copy
        already assigned to another of the device's interfaces is moved onto
        the matched one instead of a new IPAddress being created.
        """
        from dcim.models import Interface, MACAddress
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import IPAddress

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="oob-noduplicate-01")
        device = server.device
        iface_ct = ContentType.objects.get_for_model(Interface)

        # The address is recorded on an interface that does *not* hold the
        # iDRAC MAC, so the matched interface differs from the IP's holder.
        real = Interface.objects.create(
            device=device, name="iDRAC9 1", mgmt_only=True
        )
        MACAddress.objects.create(
            mac_address="AA:BB:CC:00:11:22",
            assigned_object_type=iface_ct,
            assigned_object_id=real.pk,
        )
        stray = Interface.objects.create(
            device=device, name="mgmt-old", mgmt_only=True
        )
        existing_ip = IPAddress.objects.create(
            address="10.20.30.40/24",
            assigned_object_type=iface_ct,
            assigned_object_id=stray.pk,
        )

        fake = _make_fake_client()
        fake.get_idrac_network.return_value = {
            "ipv4": "10.20.30.40",
            "prefix_length": 24,
            "mac_address": "AA:BB:CC:00:11:22",
            "fqdn": "oob-noduplicate-01.ipmi.example.com",
            "speed_mbps": 1000,
        }
        sync_server(server, client=fake)

        # Still exactly one IPAddress for that address, moved (same pk) onto
        # the interface holding the iDRAC MAC.
        self.assertEqual(
            IPAddress.objects.filter(address="10.20.30.40/24").count(), 1
        )
        existing_ip.refresh_from_db()
        self.assertEqual(existing_ip.assigned_object_id, real.pk)
        device.refresh_from_db()
        self.assertEqual(device.oob_ip_id, existing_ip.pk)


class DellSyncAllJobTest(TestCase):
    """The recurring system job fans out one DellSyncJob per DellServer."""

    def test_enqueues_a_job_per_server(self):
        from netbox_idrac_inventory.jobs import DellSyncAllJob

        server_a = _make_server(name="all-1", idrac="10.0.9.1")
        server_b = _make_server(name="all-2", idrac="10.0.9.2")
        with patch(
            "netbox_idrac_inventory.jobs.DellSyncJob.enqueue"
        ) as mock_enqueue:
            DellSyncAllJob(MagicMock()).run()
        self.assertEqual(mock_enqueue.call_count, 2)
        enqueued = {c.kwargs["instance"] for c in mock_enqueue.call_args_list}
        self.assertEqual(enqueued, {server_a, server_b})


class DellSyncJobTimeoutTest(TestCase):
    """Sync jobs get a longer RQ timeout, and overrunning it is not 'synced'."""

    def test_enqueue_sync_passes_the_configured_job_timeout(self):
        from netbox_idrac_inventory.jobs import enqueue_sync

        server = _make_server(name="timeout-enq", idrac="10.0.9.10")
        with patch(
            "netbox_idrac_inventory.jobs.DellSyncJob.enqueue"
        ) as mock_enqueue:
            enqueue_sync(server)
        self.assertEqual(mock_enqueue.call_args.kwargs["job_timeout"], 1200)

    def _run_job(self, server, *, elapsed):
        from netbox_idrac_inventory.jobs import DellSyncJob

        job = MagicMock()
        job.object = server
        with patch(
            "netbox_idrac_inventory.jobs.sync_server",
            return_value={"message": "ok"},
        ), patch(
            "netbox_idrac_inventory.jobs.get_current_job",
            return_value=MagicMock(timeout=900),
        ), patch(
            "netbox_idrac_inventory.jobs.time.monotonic",
            side_effect=[0.0, elapsed],
        ):
            DellSyncJob(job).run()

    def test_sync_that_overran_the_job_timeout_is_marked_failed(self):
        server = _make_server(name="timeout-over", idrac="10.0.9.11")
        server.sync_status = SyncStatusChoices.STATUS_SYNCED
        server.save()

        with self.assertRaises(TimeoutError):
            self._run_job(server, elapsed=905.0)

        server.refresh_from_db()
        self.assertEqual(server.sync_status, SyncStatusChoices.STATUS_FAILED)
        self.assertIn("900s job timeout", server.sync_message)

    def test_sync_within_the_job_timeout_is_left_alone(self):
        server = _make_server(name="timeout-ok", idrac="10.0.9.12")
        server.sync_status = SyncStatusChoices.STATUS_SYNCED
        server.save()

        self._run_job(server, elapsed=135.0)

        server.refresh_from_db()
        self.assertEqual(server.sync_status, SyncStatusChoices.STATUS_SYNCED)


class SyncFirmwareInventoryTest(TestCase):
    """UpdateService firmware versions enrich matching components by FQDD."""

    def test_component_firmware_enriched(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="fw-01")
        fake = _make_fake_client(firmware=[
            # Matches the default storage controller fixture by FQDD.
            {
                "name": "PERC H730P Mini",
                "version": "25.5.9.0001",
                "fqdd": "RAID.Integrated.1-1",
            },
            # No component with this name: must be ignored, not crash.
            {"name": "System CPLD", "version": "1.0.6", "fqdd": "CPLD.Embedded.1"},
        ])
        sync_server(server, client=fake)

        ctrl = server.components.get(
            component_type=ComponentTypeChoices.TYPE_CONTROLLER
        )
        # FirmwareInventory is authoritative: it overrides the version the
        # controller resource itself reported (25.5.0.0018 in the fixture).
        self.assertEqual(ctrl.firmware, "25.5.9.0001")


class SyncAllowedNetworksTest(TestCase):
    """allowed_networks blocks a sync to an out-of-policy iDRAC address."""

    def test_out_of_range_address_fails_sync(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="allow-01", idrac="192.168.77.1")
        config = {
            "allowed_networks": ["10.0.0.0/8"],
            "idrac_verify_ssl": False,
            "idrac_timeout": 30,
            "manage_idrac_interface": False,
            "update_device_serial": True,
            "idrac_default_username": "root",
            "idrac_default_password": "pw",
        }
        with patch(
            "netbox_idrac_inventory.idrac.sync._config",
            side_effect=config.__getitem__,
        ):
            with self.assertRaises(ValueError):
                sync_server(server)

        server.refresh_from_db()
        self.assertEqual(server.sync_status, SyncStatusChoices.STATUS_FAILED)
        self.assertIn("allowed_networks", server.sync_message)


def _sample_adapters(*, second_port=True):
    """Two adapters; the first has 1-2 ports (the 2nd toggles for reconcile)."""
    ports = [
        {
            "name": "NIC.Integrated.1-1",
            "mac_address": "5C:6F:69:88:06:D0",
            "link_status": "Up",
            "speed_mbps": 10000,
            "lldp_remote_chassis": "switch-lab-01",
            "lldp_remote_port": "Ethernet1/5",
        }
    ]
    if second_port:
        ports.append(
            {
                "name": "NIC.Integrated.1-2",
                "mac_address": "5C:6F:69:88:06:D1",
                "link_status": "Down",
                "speed_mbps": 10000,
                "lldp_remote_chassis": "",
                "lldp_remote_port": "",
            }
        )
    return [
        {
            "name": "NIC.Integrated.1",
            "manufacturer": "Broadcom Inc.",
            "model": "BRCM 2P 10G SFP 57412S OCP NIC",
            "part_number": "0CP610",
            "serial": "VNFCVBA1CC00AJ",
            "firmware": "36.11.73.00",
            "numa_node": "1",
            "ports": ports,
        }
    ]


class SyncNetworkAdaptersTest(TestCase):
    """Network adapters become Modules in ModuleBays; ports become Interfaces."""

    def test_modules_and_interfaces_created(self):
        from dcim.models import Interface, ModuleBay, ModuleType

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="net-01")
        fake = _make_fake_client(network_adapters=_sample_adapters())
        sync_server(server, client=fake)

        device = server.device
        bay = ModuleBay.objects.get(device=device, name="NIC.Integrated.1")
        module = bay.installed_module
        self.assertIsNotNone(module)
        self.assertEqual(module.serial, "VNFCVBA1CC00AJ")

        mtype = ModuleType.objects.get(model="BRCM 2P 10G SFP 57412S OCP NIC")
        self.assertEqual(mtype.part_number, "0CP610")
        self.assertEqual(module.module_type, mtype)
        self.assertEqual(bay.custom_field_data.get("numa_node"), "1")

        ifaces = Interface.objects.filter(device=device)
        self.assertEqual(ifaces.count(), 2)
        port1 = ifaces.get(name="NIC.Integrated.1-1")
        self.assertEqual(port1.module, module)
        self.assertEqual(port1.type, "10gbase-x-sfpp")
        self.assertEqual(
            port1.primary_mac_address.mac_address, "5C:6F:69:88:06:D0"
        )
        # LLDP neighbour stored in custom fields.
        self.assertEqual(
            port1.custom_field_data.get("lldp_remote_chassis"), "switch-lab-01"
        )
        self.assertEqual(
            port1.custom_field_data.get("lldp_remote_port"), "Ethernet1/5"
        )

    def test_preexisting_interface_matched_by_mac_is_reused_not_duplicated(self):
        """
        A device onboarded before this plugin may already have an interface
        under a name iDRAC doesn't report (e.g. "eth0"), with a real Cable
        attached. Syncing must adopt that interface (matched by its already-
        recorded MAC, then renamed to the Dell port name) instead of
        creating a second, duplicate interface and orphaning the cable.
        """
        from dcim.models import (
            Cable,
            Device,
            DeviceRole,
            DeviceType,
            Interface,
            MACAddress,
            Manufacturer,
            Site,
        )
        from django.contrib.contenttypes.models import ContentType

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="preexisting-01")
        device = server.device

        # Pre-existing interface, manually named, with the real-world MAC
        # already recorded, cabled to another device's port.
        iface_ct = ContentType.objects.get_for_model(Interface)
        old_iface = Interface.objects.create(
            device=device, name="eth0", type="10gbase-x-sfpp"
        )
        macobj = MACAddress.objects.create(
            mac_address="5C:6F:69:88:06:D0",
            assigned_object_type=iface_ct,
            assigned_object_id=old_iface.pk,
        )
        old_iface.primary_mac_address = macobj
        old_iface.save()

        site, _ = Site.objects.get_or_create(name="Cable Test", slug="cable-test")
        role, _ = DeviceRole.objects.get_or_create(name="Switch", slug="switch")
        mfr, _ = Manufacturer.objects.get_or_create(name="Generic", slug="generic")
        dt, _ = DeviceType.objects.get_or_create(
            manufacturer=mfr, model="Switch", slug="switch"
        )
        switch = Device.objects.create(
            name="switch-01", site=site, device_type=dt, role=role
        )
        switch_iface = Interface.objects.create(
            device=switch, name="Ethernet1", type="10gbase-x-sfpp"
        )
        cable = Cable.objects.create()
        cable.a_terminations = [old_iface]
        cable.b_terminations = [switch_iface]
        cable.save()

        sync_server(server, client=_make_fake_client(
            network_adapters=_sample_adapters()))

        # No duplicate: the pre-existing interface was reused and renamed.
        self.assertEqual(Interface.objects.filter(device=device).count(), 2)
        old_iface.refresh_from_db()
        self.assertEqual(old_iface.name, "NIC.Integrated.1-1")

        # The cable is still attached to the same (renamed) interface.
        self.assertEqual(old_iface.cable_id, cable.pk)

    def test_upgrade_from_state_left_by_a_pre_mac_matching_sync(self):
        """
        A device synced before ports were matched by MAC holds *both* the
        original interface (real MAC + cable) and the duplicate that sync
        created under the Dell port name. Renaming the original onto that
        name violates the unique (device, name) constraint, so syncing such
        a device must resolve the clash — by dropping the empty duplicate —
        rather than raising IntegrityError on every subsequent sync.
        """
        from dcim.models import Interface, MACAddress
        from django.contrib.contenttypes.models import ContentType

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="upgrade-dupe-01")
        device = server.device
        iface_ct = ContentType.objects.get_for_model(Interface)

        original = Interface.objects.create(
            device=device, name="eth0", type="10gbase-x-sfpp"
        )
        MACAddress.objects.create(
            mac_address="5C:6F:69:88:06:D0",
            assigned_object_type=iface_ct,
            assigned_object_id=original.pk,
        )
        duplicate = Interface.objects.create(
            device=device, name="NIC.Integrated.1-1", type="10gbase-x-sfpp"
        )
        MACAddress.objects.create(
            mac_address="5C:6F:69:88:06:D0",
            assigned_object_type=iface_ct,
            assigned_object_id=duplicate.pk,
        )

        sync_server(server, client=_make_fake_client(
            network_adapters=_sample_adapters(second_port=False)))

        # The empty duplicate is gone; the original kept its identity (pk)
        # and now carries the Dell port name.
        self.assertEqual(Interface.objects.filter(device=device).count(), 1)
        surviving = Interface.objects.get(device=device)
        self.assertEqual(surviving.pk, original.pk)
        self.assertEqual(surviving.name, "NIC.Integrated.1-1")
        self.assertFalse(Interface.objects.filter(pk=duplicate.pk).exists())

    def test_clash_where_both_interfaces_carry_data_is_skipped(self):
        """
        When the MAC-matched interface and the name-holding one both carry a
        cable or IPs, the plugin cannot know which to keep: it must leave
        both alone rather than delete or rename either.
        """
        from dcim.models import Interface, MACAddress
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import IPAddress

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="upgrade-ambiguous-01")
        device = server.device
        iface_ct = ContentType.objects.get_for_model(Interface)

        original = Interface.objects.create(
            device=device, name="eth0", type="10gbase-x-sfpp"
        )
        MACAddress.objects.create(
            mac_address="5C:6F:69:88:06:D0",
            assigned_object_type=iface_ct,
            assigned_object_id=original.pk,
        )
        IPAddress.objects.create(
            address="10.99.0.1/24",
            assigned_object_type=iface_ct,
            assigned_object_id=original.pk,
        )
        other = Interface.objects.create(
            device=device, name="NIC.Integrated.1-1", type="10gbase-x-sfpp"
        )
        IPAddress.objects.create(
            address="10.99.0.2/24",
            assigned_object_type=iface_ct,
            assigned_object_id=other.pk,
        )

        sync_server(server, client=_make_fake_client(
            network_adapters=_sample_adapters(second_port=False)))

        # Both survive, untouched: no rename, no deletion, no crash.
        self.assertEqual(Interface.objects.filter(device=device).count(), 2)
        original.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(original.name, "eth0")
        self.assertEqual(other.name, "NIC.Integrated.1-1")

    def test_removed_port_is_deleted(self):
        from dcim.models import Interface

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="net-recon-01")

        sync_server(server, client=_make_fake_client(
            network_adapters=_sample_adapters(second_port=True)))
        self.assertEqual(Interface.objects.filter(device=server.device).count(), 2)

        # Second sync reports only one port -> the other interface is removed.
        sync_server(server, client=_make_fake_client(
            network_adapters=_sample_adapters(second_port=False)))
        names = set(
            Interface.objects.filter(device=server.device)
            .values_list("name", flat=True)
        )
        self.assertEqual(names, {"NIC.Integrated.1-1"})

    def test_empty_adapter_list_does_not_wipe(self):
        """A sync where iDRAC reports no adapters (likely a transient getter
        failure) must keep the existing modules and interfaces."""
        from dcim.models import Interface, ModuleBay

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="net-guard-01")

        sync_server(server, client=_make_fake_client(
            network_adapters=_sample_adapters()))
        self.assertEqual(Interface.objects.filter(device=server.device).count(), 2)

        sync_server(server, client=_make_fake_client(network_adapters=[]))
        self.assertEqual(Interface.objects.filter(device=server.device).count(), 2)
        self.assertTrue(
            ModuleBay.objects.filter(
                device=server.device, name="NIC.Integrated.1"
            ).exists()
        )



class SyncFibreChannelPortTest(TestCase):
    """Fibre Channel ports report an 8-byte WWPN, not an Ethernet MAC."""

    def _fc_adapters(self):
        return [
            {
                "name": "FC.Slot.3",
                "manufacturer": "QLogic",
                "model": "QLogic 2x32Gb QLE2772 FC HBA",
                "part_number": "0123",
                "serial": "FC0001",
                "firmware": "9.10.07",
                "numa_node": "0",
                "ports": [
                    {
                        "name": "FC.Slot.3-1",
                        "mac_address": "20:00:00:25:B5:00:00:01",
                        "link_status": "Up",
                        "speed_mbps": 32000,
                        "lldp_remote_chassis": "",
                        "lldp_remote_port": "",
                    },
                    {
                        "name": "FC.Slot.3-2",
                        "mac_address": "20:00:00:25:B5:00:00:02",
                        "link_status": "Up",
                        "speed_mbps": 32000,
                        "lldp_remote_chassis": "",
                        "lldp_remote_port": "",
                    },
                ],
            }
        ]

    def test_fc_wwpn_does_not_fail_sync(self):
        """A WWPN in mac_address must not raise ValidationError / fail sync."""
        from dcim.models import Interface, MACAddress

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="fc-01")
        result = sync_server(
            server, client=_make_fake_client(network_adapters=self._fc_adapters())
        )

        server.refresh_from_db()
        self.assertEqual(server.sync_status, SyncStatusChoices.STATUS_SYNCED)
        self.assertEqual(result["network_interfaces"], 2)

        # Both FC ports become interfaces, without a MAC address attached.
        for name in ("FC.Slot.3-1", "FC.Slot.3-2"):
            iface = Interface.objects.get(device=server.device, name=name)
            self.assertIsNone(iface.primary_mac_address)
        self.assertEqual(
            MACAddress.objects.filter(
                mac_address__icontains="00:25:B5:00:00",
            ).count(),
            0,
        )

    def test_fc_adapter_next_to_a_nic_does_not_block_the_nic(self):
        """The NIC ports of the same device still get their MAC addresses."""
        from dcim.models import Interface

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="fc-nic-01")
        sync_server(
            server,
            client=_make_fake_client(
                network_adapters=_sample_adapters() + self._fc_adapters()
            ),
        )

        nic = Interface.objects.get(
            device=server.device, name="NIC.Integrated.1-1"
        )
        self.assertEqual(
            nic.primary_mac_address.mac_address, "5C:6F:69:88:06:D0"
        )
        fc = Interface.objects.get(device=server.device, name="FC.Slot.3-1")
        self.assertIsNone(fc.primary_mac_address)

    def test_idrac_interface_ignores_non_mac_address(self):
        """A WWPN reported for the iDRAC NIC does not break the mgmt sync."""
        from dcim.models import Interface

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="fc-oob-01")
        fake = _make_fake_client()
        fake.get_idrac_network.return_value = {
            "ipv4": "10.20.30.41",
            "prefix_length": 24,
            "gateway": "10.20.30.1",
            "mac_address": "20:00:00:25:B5:00:00:09",
            "hostname": "fc-oob-01",
            "fqdn": "fc-oob-01.example.com",
            "speed_mbps": 1000,
        }
        sync_server(server, client=fake)

        server.refresh_from_db()
        self.assertEqual(server.sync_status, SyncStatusChoices.STATUS_SYNCED)
        iface = Interface.objects.get(device=server.device, name="iDRAC")
        self.assertTrue(iface.mgmt_only)
        self.assertIsNone(iface.primary_mac_address)
        device = server.device
        device.refresh_from_db()
        self.assertEqual(str(device.oob_ip.address), "10.20.30.41/24")

def _slot_adapter(fqdd: str, mac_prefix: str = "AA:BB:CC:DD:EE"):
    """One 2-port adapter named *fqdd* (e.g. "NIC.Slot.2")."""
    return {
        "name": fqdd,
        "manufacturer": "Intel",
        "model": "Intel(R) GbE 4P I350-t Adapter",
        "part_number": "",
        "serial": f"SER-{fqdd}",
        "firmware": "",
        "numa_node": "",
        "ports": [
            {
                "name": f"{fqdd}-{n}",
                "mac_address": f"{mac_prefix}:0{n}",
                "link_status": "Up",
                "speed_mbps": 1000,
                "lldp_remote_chassis": "",
                "lldp_remote_port": "",
            }
            for n in (1, 2)
        ],
    }


class SyncDeviceTypeModuleBaysTest(TestCase):
    """Adapters go into the Dell model's module bays; empty bays are kept."""

    def _server_on_typed_device(self, name: str):
        from dcim.models import DeviceType, Manufacturer, ModuleBayTemplate

        server = _make_server(name=name)
        # The type the sync resolves the fake client's model to.
        mfr, _ = Manufacturer.objects.get_or_create(name="Dell", slug="dell")
        dtype, _ = DeviceType.objects.get_or_create(
            manufacturer=mfr, model="PowerEdge R640",
            defaults={"slug": "poweredge-r640"},
        )
        for bay_name, position in (
            ("Network Daughter Card slot 1", "NDC-1"),
            ("PCIe-Gen3 1", "PCIE1"),
            ("PCIe-Gen3 2", "PCIE2"),
        ):
            ModuleBayTemplate.objects.get_or_create(
                device_type=dtype, name=bay_name, defaults={"position": position}
            )
        return server, dtype

    def _bays(self, device):
        from dcim.models import ModuleBay

        return {
            bay.name: (bay.installed_module.module_type.model
                       if getattr(bay, "installed_module", None) else None)
            for bay in ModuleBay.objects.filter(device=device)
        }

    def test_adapter_fills_the_model_bay_and_empty_bays_exist(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server, _ = self._server_on_typed_device("bays-01")
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.2")]))

        self.assertEqual(self._bays(server.device), {
            "Network Daughter Card slot 1": None,
            "PCIe-Gen3 1": None,
            "PCIe-Gen3 2": "Intel(R) GbE 4P I350-t Adapter",
        })

    @staticmethod
    def _pcie(fqdd, slot, model="Mellanox ConnectX-5 MCX516A-CCAT"):
        return {
            "name": fqdd, "manufacturer": "Mellanox Technologies", "model": model,
            "serial": "", "part_number": "", "firmware": "", "health": "OK",
            "slot": f"Slot {slot}", "pcie_id": f"{slot}-0",
            "device_class": "NetworkController", "vendor_id": "0x15b3",
            "device_id": "0x1017", "subsystem_vendor_id": "0x15b3",
            "subsystem_id": "0x0007", "pcie_type": "Gen3", "lanes": 16,
            "dell_qualified": False,
        }

    def test_pcie_card_fills_its_empty_slot_bay(self):
        from dcim.models import Module

        from netbox_idrac_inventory.idrac.sync import sync_server

        server, _ = self._server_on_typed_device("bays-pcie-01")
        client = _make_fake_client()
        client.get_pcie_devices.return_value = [self._pcie("NIC.Slot.1", 1)]
        sync_server(server, client=client)

        self.assertEqual(
            self._bays(server.device)["PCIe-Gen3 1"], "Mellanox ConnectX-5 MCX516A-CCAT")
        module = Module.objects.get(device=server.device, module_bay__name="PCIe-Gen3 1")
        self.assertEqual(module.description, "iDRAC PCIe: NIC.Slot.1")
        self.assertFalse(module.interfaces.exists())

    def test_pcie_card_does_not_replace_the_network_adapter(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server, _ = self._server_on_typed_device("bays-pcie-02")
        client = _make_fake_client(network_adapters=[_slot_adapter("NIC.Slot.2")])
        client.get_pcie_devices.return_value = [
            self._pcie("NIC.Slot.2", 2, model="Ethernet I350 PCIe")]
        sync_server(server, client=client)

        self.assertEqual(
            self._bays(server.device)["PCIe-Gen3 2"], "Intel(R) GbE 4P I350-t Adapter")

    def test_pcie_module_removed_when_card_is_gone(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server, _ = self._server_on_typed_device("bays-pcie-03")
        client = _make_fake_client()
        client.get_pcie_devices.return_value = [
            self._pcie("NIC.Slot.1", 1), self._pcie("NIC.Slot.2", 2)]
        sync_server(server, client=client)
        client.get_pcie_devices.return_value = [self._pcie("NIC.Slot.2", 2)]
        sync_server(server, client=client)

        bays = self._bays(server.device)
        self.assertIsNone(bays["PCIe-Gen3 1"])
        self.assertEqual(bays["PCIe-Gen3 2"], "Mellanox ConnectX-5 MCX516A-CCAT")

    def test_integrated_nic_goes_to_the_ndc_bay(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server, _ = self._server_on_typed_device("bays-02")
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Integrated.1")]))

        self.assertEqual(
            self._bays(server.device)["Network Daughter Card slot 1"],
            "Intel(R) GbE 4P I350-t Adapter",
        )
        self.assertNotIn("NIC.Integrated.1", self._bays(server.device))

    def test_adapter_without_a_model_bay_keeps_a_plugin_bay(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server, _ = self._server_on_typed_device("bays-03")
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.7")]))

        self.assertEqual(
            self._bays(server.device)["NIC.Slot.7"],
            "Intel(R) GbE 4P I350-t Adapter",
        )

    def test_module_from_a_plugin_bay_moves_with_its_ip(self):
        """Devices synced before device-type bays existed: the module moves
        into the model bay and its interfaces keep their IPs."""
        from dcim.models import Interface, ModuleBay
        from ipam.models import IPAddress

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="bays-04")
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.1")]))
        self.assertTrue(
            ModuleBay.objects.filter(device=server.device, name="NIC.Slot.1").exists()
        )
        iface = Interface.objects.get(device=server.device, name="NIC.Slot.1-1")
        ip = IPAddress.objects.create(address="192.0.2.10/24", assigned_object=iface)

        # The type now defines its bays.
        _, dtype = self._server_on_typed_device("bays-04-type")
        server.device.device_type = dtype
        server.device.save()
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.1")]))

        bays = self._bays(server.device)
        self.assertNotIn("NIC.Slot.1", bays)
        self.assertEqual(bays["PCIe-Gen3 1"], "Intel(R) GbE 4P I350-t Adapter")
        ip.refresh_from_db()
        self.assertEqual(ip.assigned_object_id, iface.pk)
        iface.refresh_from_db()
        self.assertEqual(iface.module.module_bay.name, "PCIe-Gen3 1")

    def test_hand_entered_module_without_data_is_replaced(self):
        from dcim.models import Module, ModuleBay, ModuleType

        from netbox_idrac_inventory.idrac.sync import _ensure_template_bays, sync_server

        server, dtype = self._server_on_typed_device("bays-05")
        server.device.device_type = dtype
        server.device.save()
        _ensure_template_bays(server.device, logging.getLogger(__name__))
        bay = ModuleBay.objects.get(device=server.device, name="PCIe-Gen3 1")
        manual_type = ModuleType.objects.create(
            manufacturer=dtype.manufacturer, model="Hand-entered card")
        Module.objects.create(device=server.device, module_bay=bay,
                              module_type=manual_type)

        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.1")]))

        self.assertEqual(self._bays(server.device)["PCIe-Gen3 1"],
                         "Intel(R) GbE 4P I350-t Adapter")

    def test_hand_entered_module_with_an_ip_is_kept(self):
        from dcim.models import Interface, Module, ModuleBay, ModuleType
        from ipam.models import IPAddress

        from netbox_idrac_inventory.idrac.sync import _ensure_template_bays, sync_server

        server, dtype = self._server_on_typed_device("bays-06")
        server.device.device_type = dtype
        server.device.save()
        _ensure_template_bays(server.device, logging.getLogger(__name__))
        bay = ModuleBay.objects.get(device=server.device, name="PCIe-Gen3 1")
        manual_type = ModuleType.objects.create(
            manufacturer=dtype.manufacturer, model="Hand-entered card")
        module = Module.objects.create(device=server.device, module_bay=bay,
                                       module_type=manual_type)
        iface = Interface.objects.create(device=server.device, module=module,
                                         name="manual0", type="1000base-t")
        IPAddress.objects.create(address="192.0.2.20/24", assigned_object=iface)

        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.1")]))

        bays = self._bays(server.device)
        self.assertEqual(bays["PCIe-Gen3 1"], "Hand-entered card")
        self.assertEqual(bays["NIC.Slot.1"], "Intel(R) GbE 4P I350-t Adapter")

    def test_removed_adapter_empties_the_model_bay_but_keeps_it(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server, _ = self._server_on_typed_device("bays-07")
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.1"),
                              _slot_adapter("NIC.Slot.2", "AA:BB:CC:DD:EF")]))
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.2", "AA:BB:CC:DD:EF")]))

        bays = self._bays(server.device)
        self.assertIsNone(bays["PCIe-Gen3 1"])
        self.assertEqual(bays["PCIe-Gen3 2"], "Intel(R) GbE 4P I350-t Adapter")


class SyncPartialNetworkReadTest(TestCase):
    """An iDRAC read error must not be mistaken for removed hardware."""

    def test_unread_port_keeps_its_interface(self):
        from dcim.models import Interface

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="partial-01")
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.1")]))
        self.assertEqual(
            Interface.objects.filter(device=server.device, name__startswith="NIC.").count(), 2
        )

        # Port 2 could not be read this time (e.g. transient DNS failure).
        partial = _slot_adapter("NIC.Slot.1")
        partial["ports"] = partial["ports"][:1]
        partial["ports_complete"] = False
        sync_server(server, client=_make_fake_client(network_adapters=[partial]))

        self.assertTrue(
            Interface.objects.filter(device=server.device, name="NIC.Slot.1-2").exists()
        )

    def test_really_removed_port_is_still_deleted(self):
        from dcim.models import Interface

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="partial-02")
        sync_server(server, client=_make_fake_client(
            network_adapters=[_slot_adapter("NIC.Slot.1")]))
        complete = _slot_adapter("NIC.Slot.1")
        complete["ports"] = complete["ports"][:1]
        complete["ports_complete"] = True
        sync_server(server, client=_make_fake_client(network_adapters=[complete]))

        self.assertFalse(
            Interface.objects.filter(device=server.device, name="NIC.Slot.1-2").exists()
        )

    def test_unread_adapter_keeps_its_module(self):
        from dcim.models import ModuleBay

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="partial-03")
        sync_server(server, client=_make_fake_client(network_adapters=[
            _slot_adapter("NIC.Slot.1"),
            _slot_adapter("NIC.Slot.2", "AA:BB:CC:DD:EF"),
        ]))

        # NIC.Slot.2 failed to read: the client flags the list as partial.
        fake = _make_fake_client(network_adapters=[_slot_adapter("NIC.Slot.1")])
        fake.network_adapters_complete = False
        sync_server(server, client=fake)

        bay = ModuleBay.objects.get(device=server.device, name="NIC.Slot.2")
        self.assertIsNotNone(getattr(bay, "installed_module", None))


class AdapterPortMacTest(TestCase):
    """A port listing every MAC of its adapter gets its own function's MAC."""

    A = "/redfish/v1/Chassis/System.Embedded.1/NetworkAdapters/NIC.Slot.4"
    BOTH = ["B4:96:91:A2:FD:F1", "B4:96:91:A2:FD:F0"]

    def _conn(self):
        pages = {
            f"{self.A}/NetworkPorts": {"Members": [
                {"@odata.id": f"{self.A}/NetworkPorts/NIC.Slot.4-1"},
                {"@odata.id": f"{self.A}/NetworkPorts/NIC.Slot.4-2"},
            ]},
            f"{self.A}/NetworkPorts/NIC.Slot.4-1": {
                "Id": "NIC.Slot.4-1", "AssociatedNetworkAddresses": self.BOTH},
            f"{self.A}/NetworkPorts/NIC.Slot.4-2": {
                "Id": "NIC.Slot.4-2", "AssociatedNetworkAddresses": self.BOTH},
            f"{self.A}/NetworkDeviceFunctions/NIC.Slot.4-1": {
                "Ethernet": {"PermanentMACAddress": "B4:96:91:A2:FD:F0"}},
            f"{self.A}/NetworkDeviceFunctions/NIC.Slot.4-2": {
                "Ethernet": {"PermanentMACAddress": "B4:96:91:A2:FD:F1"}},
        }

        def get(path):
            if path not in pages:
                raise RuntimeError(f"404 {path}")
            resp = MagicMock()
            resp.json.return_value = pages[path]
            return resp

        conn = MagicMock()
        conn.get.side_effect = get
        return conn

    def test_each_port_gets_its_function_mac(self):
        from netbox_idrac_inventory.idrac.client import IdracClient

        client = IdracClient("idrac.example", "root", "x")
        adapter = {
            "@odata.id": self.A,
            "NetworkPorts": {"@odata.id": f"{self.A}/NetworkPorts"},
        }
        result = client._get_adapter_ports(self._conn(), adapter)
        macs = {p["name"]: p["mac_address"] for p in result["ports"]}
        self.assertEqual(
            macs,
            {"NIC.Slot.4-1": "B4:96:91:A2:FD:F0", "NIC.Slot.4-2": "B4:96:91:A2:FD:F1"},
        )

    def test_falls_back_to_system_ethernet_interface(self):
        """Empty device functions (host off): use System EthernetInterfaces."""
        from netbox_idrac_inventory.idrac.client import IdracClient

        conn = self._conn()
        pages_get = conn.get.side_effect
        sys_path = "/redfish/v1/Systems/System.Embedded.1"
        extra = {
            f"{self.A}/NetworkDeviceFunctions/NIC.Slot.4-1": {"Ethernet": {}},
            f"{self.A}/NetworkDeviceFunctions/NIC.Slot.4-2": {"Ethernet": {}},
            f"{sys_path}/EthernetInterfaces/NIC.Slot.4-1": {"MACAddress": "B4:96:91:A2:FD:F0"},
            f"{sys_path}/EthernetInterfaces/NIC.Slot.4-2": {"MACAddress": "B4:96:91:A2:FD:F1"},
        }

        def get(path):
            if path in extra:
                resp = MagicMock()
                resp.json.return_value = extra[path]
                return resp
            return pages_get(path)

        conn.get.side_effect = get
        client = IdracClient("idrac.example", "root", "x")
        client._system_path = sys_path
        adapter = {
            "@odata.id": self.A,
            "NetworkPorts": {"@odata.id": f"{self.A}/NetworkPorts"},
        }
        macs = {p["name"]: p["mac_address"] for p in client._get_adapter_ports(conn, adapter)["ports"]}
        self.assertEqual(
            macs,
            {"NIC.Slot.4-1": "B4:96:91:A2:FD:F0", "NIC.Slot.4-2": "B4:96:91:A2:FD:F1"},
        )


class SyncStaleSecondaryMacTest(TestCase):
    """A leftover secondary MAC must not pull another port onto an interface."""

    def test_stale_mac_does_not_fold_ports(self):
        from dcim.models import Interface, MACAddress
        from django.contrib.contenttypes.models import ContentType

        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="stale-mac-01")
        device = server.device
        sync_server(server, client=_make_fake_client(network_adapters=_sample_adapters()))

        # Leftover of an earlier bad sync: port 1 also carries port 2's MAC.
        port1 = Interface.objects.get(device=device, name="NIC.Integrated.1-1")
        port2 = Interface.objects.get(device=device, name="NIC.Integrated.1-2")
        port2.primary_mac_address = None
        port2.save()
        MACAddress.objects.filter(mac_address="5C:6F:69:88:06:D1").delete()
        MACAddress.objects.create(
            mac_address="5C:6F:69:88:06:D1",
            assigned_object_type=ContentType.objects.get_for_model(Interface),
            assigned_object_id=port1.pk,
        )

        sync_server(server, client=_make_fake_client(network_adapters=_sample_adapters()))

        names = set(
            Interface.objects.filter(device=device).values_list("name", flat=True)
        )
        self.assertEqual(names, {"NIC.Integrated.1-1", "NIC.Integrated.1-2"})
        port1.refresh_from_db()
        self.assertEqual(port1.primary_mac_address.mac_address, "5C:6F:69:88:06:D0")
        self.assertEqual(
            list(port1.mac_addresses.values_list("mac_address", flat=True)),
            ["5C:6F:69:88:06:D0"],
        )
        self.assertEqual(
            Interface.objects.get(device=device, name="NIC.Integrated.1-2")
            .primary_mac_address.mac_address,
            "5C:6F:69:88:06:D1",
        )


class PcieDevicesClientTest(TestCase):
    """get_pcie_devices: cards only, FQDD names, rNDC controllers kept apart."""

    SYS = "/redfish/v1/Systems/System.Embedded.1"
    DEV = "/redfish/v1/Chassis/System.Embedded.1/PCIeDevices"

    def _device(self, dev_id, name, manufacturer, slot=None):
        device = {
            "Id": dev_id, "Name": name, "Manufacturer": manufacturer,
            "Status": {"Health": "OK"},
            "PCIeInterface": {"PCIeType": "Gen3", "LanesInUse": 16},
            "Links": {"PCIeFunctions": [{"@odata.id": f"{self.DEV}/{dev_id}/PCIeFunctions/{dev_id}-0"}]},
        }
        if slot is not None:
            device["Slot"] = {"Location": {"PartLocation": {
                "LocationType": "Slot", "LocationOrdinalValue": slot}}}
        return device

    @staticmethod
    def _function(device_class, fqdd, subsystem_vendor):
        return {
            "DeviceClass": device_class, "VendorId": "0x15b3", "DeviceId": "0x1017",
            "SubsystemVendorId": subsystem_vendor, "SubsystemId": "0x0007",
            "Oem": {"Dell": {"DellPCIeFunction": {"Id": fqdd}}},
        }

    def _client(self):
        from netbox_idrac_inventory.idrac.client import IdracClient

        devices = {
            "59-0": (self._device("59-0", "Mellanox ConnectX-5 MCX516A-CCAT",
                                  "Mellanox Technologies", slot=1),
                     self._function("NetworkController", "NIC.Slot.1-2", "0x15b3")),
            "25-0": (self._device("25-0", "Ethernet 10G X710 rNDC", "Intel Corporation"),
                     self._function("NetworkController", "NIC.Integrated.1-2-1", "0x1028")),
            "1-0": (self._device("1-0", "I350 Gigabit Network Connection", "Intel Corporation"),
                    self._function("NetworkController", "NIC.Integrated.1-4-1", "0x1028")),
            "0-0": (self._device("0-0", "Sky Lake-E DMI3 Registers", "Intel Corporation"),
                    self._function("Bridge", "HostBridge.Embedded.1-1", "0x8086")),
            "0-17": (self._device("0-17", "SSATA Controller", "Intel Corporation"),
                     self._function("MassStorageController", "AHCI.Embedded.1-1", "0x1028")),
        }
        pages = {}
        for dev_id, (device, function) in devices.items():
            pages[f"{self.DEV}/{dev_id}"] = device
            pages[f"{self.DEV}/{dev_id}/PCIeFunctions/{dev_id}-0"] = function

        def get(path):
            if path not in pages:
                raise RuntimeError(f"404 {path}")
            resp = MagicMock()
            resp.json.return_value = pages[path]
            return resp

        system = MagicMock()
        system.json = {"PCIeDevices": [{"@odata.id": f"{self.DEV}/{d}"} for d in devices]}
        system._conn.get.side_effect = get
        client = IdracClient("idrac.example", "root", "x")
        client._get_system = MagicMock(return_value=system)
        return client

    def test_lists_cards_and_skips_chipset(self):
        result = {d["name"]: d for d in self._client().get_pcie_devices()}
        self.assertEqual(
            sorted(result),
            ["NIC.Integrated.1:1-0", "NIC.Integrated.1:25-0", "NIC.Slot.1"],
        )
        card = result["NIC.Slot.1"]
        self.assertEqual(card["slot"], "Slot 1")
        self.assertEqual(card["model"], "Mellanox ConnectX-5 MCX516A-CCAT")
        self.assertEqual(card["device_class"], "NetworkController")
        self.assertFalse(card["dell_qualified"])
        self.assertTrue(result["NIC.Integrated.1:25-0"]["dell_qualified"])


class SyncPcieDevicesTest(TestCase):
    """PCIe cards land as DellComponent rows of type pcie."""

    def test_pcie_components_created(self):
        from netbox_idrac_inventory.idrac.sync import sync_server

        server = _make_server(name="pcie-01", idrac="10.0.1.40")
        client = _make_fake_client()
        client.get_pcie_devices.return_value = [{
            "name": "NIC.Slot.1", "manufacturer": "Mellanox Technologies",
            "model": "Mellanox ConnectX-5 MCX516A-CCAT", "serial": "", "part_number": "",
            "firmware": "", "health": "OK", "slot": "Slot 1", "pcie_id": "59-0",
            "device_class": "NetworkController", "vendor_id": "0x15b3",
            "device_id": "0x1017", "subsystem_vendor_id": "0x15b3",
            "subsystem_id": "0x0007", "pcie_type": "Gen3", "lanes": 16,
            "dell_qualified": False,
        }]
        sync_server(server, client=client, logger=logging.getLogger("test"))
        comp = DellComponent.objects.get(
            server=server, component_type=ComponentTypeChoices.TYPE_PCIE)
        self.assertEqual(comp.name, "NIC.Slot.1")
        self.assertEqual(comp.data["slot"], "Slot 1")
        self.assertFalse(comp.data["dell_qualified"])
