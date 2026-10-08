# Tests for scan-range target expansion and the discovery engine.
from unittest.mock import MagicMock, patch

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.test import TestCase

from netbox_idrac_inventory.models import DellScanRange, DellServer
from netbox_idrac_inventory.utils import expand_targets


class ExpandTargetsTest(TestCase):
    def test_cidr_excludes_network_and_broadcast(self):
        ips = expand_targets("10.0.0.0/30")
        self.assertEqual(ips, ["10.0.0.1", "10.0.0.2"])

    def test_short_dashed_range(self):
        self.assertEqual(
            expand_targets("10.0.0.10-12"),
            ["10.0.0.10", "10.0.0.11", "10.0.0.12"],
        )

    def test_full_dashed_range_and_single_and_dedup(self):
        ips = expand_targets("10.0.0.1-10.0.0.2, 10.0.0.2 host.example.com")
        self.assertEqual(ips, ["10.0.0.1", "10.0.0.2", "host.example.com"])

    def test_limit_exceeded(self):
        with self.assertRaises(ValueError):
            expand_targets("10.0.0.0/8", limit=100)


class DiscoverRangeTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name="Disc", slug="disc")
        cls.role = DeviceRole.objects.create(name="Srv", slug="srv")

    def setUp(self):
        # Run against the plugin default (no allowed_networks), whatever the
        # host NetBox configures: a deployment restricting it to its own
        # networks would otherwise reject the 10.50.0.x test targets.
        from netbox_idrac_inventory.idrac import discovery

        real = discovery.get_plugin_config
        patcher = patch(
            "netbox_idrac_inventory.idrac.discovery.get_plugin_config",
            side_effect=lambda plugin, key: (
                [] if key == "allowed_networks" else real(plugin, key)
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _range(self, targets="10.50.0.5"):
        return DellScanRange.objects.create(
            name="r", targets=targets, site=self.site, role=self.role,
        )

    def _fake_client(self, service_tag):
        client = MagicMock()
        client.get_system_info.return_value = {
            "service_tag": service_tag, "host_name": "disc-host",
        }
        client.get_idrac_network.return_value = {}
        return client

    def test_creates_device_for_new_host(self):
        from netbox_idrac_inventory.idrac.discovery import discover_range

        scan = self._range()
        with patch(
            "netbox_idrac_inventory.idrac.discovery.IdracClient",
            return_value=self._fake_client("NEWTAG1"),
        ), patch("netbox_idrac_inventory.idrac.discovery.sync_server"):
            result = discover_range(scan)

        self.assertEqual(result["created"], 1)
        server = DellServer.objects.get(idrac_address="10.50.0.5")
        self.assertEqual(server.device.name, "disc-host")
        self.assertFalse(server.site_confirmed)

    def test_new_device_message_notes_review(self):
        from netbox_idrac_inventory.idrac.discovery import discover_range

        scan = self._range()
        with patch(
            "netbox_idrac_inventory.idrac.discovery.IdracClient",
            return_value=self._fake_client("NEWTAG2"),
        ), patch("netbox_idrac_inventory.idrac.discovery.sync_server"):
            result = discover_range(scan)

        self.assertEqual(result["needs_review"], 1)
        self.assertIn("need site confirmation", result["message"])

    def test_links_existing_device_by_service_tag(self):
        from netbox_idrac_inventory.idrac.discovery import discover_range

        mfr = Manufacturer.objects.create(name="Dell", slug="dell")
        dt = DeviceType.objects.create(
            manufacturer=mfr, model="R450", slug="r450")
        existing = Device.objects.create(
            name="already-here", site=self.site, role=self.role,
            device_type=dt, serial="EXISTTAG")

        scan = self._range(targets="10.50.0.9")
        with patch(
            "netbox_idrac_inventory.idrac.discovery.IdracClient",
            return_value=self._fake_client("EXISTTAG"),
        ), patch("netbox_idrac_inventory.idrac.discovery.sync_server"):
            result = discover_range(scan)

        self.assertEqual(result["created"], 0)
        self.assertEqual(result["linked"], 1)
        server = DellServer.objects.get(idrac_address="10.50.0.9")
        self.assertEqual(server.device, existing)
        self.assertTrue(server.site_confirmed)

    def test_skips_already_managed(self):
        from netbox_idrac_inventory.idrac.discovery import discover_range

        mfr = Manufacturer.objects.create(name="Dell", slug="dell")
        dt = DeviceType.objects.create(
            manufacturer=mfr, model="R450", slug="r450")
        dev = Device.objects.create(
            name="managed", site=self.site, role=self.role, device_type=dt)
        DellServer.objects.create(device=dev, idrac_address="10.50.0.5")

        scan = self._range(targets="10.50.0.5")
        with patch(
            "netbox_idrac_inventory.idrac.discovery.IdracClient"
        ) as mock_client:
            result = discover_range(scan)

        mock_client.assert_not_called()  # never probed
        self.assertEqual(result["skipped"], 1)

    def test_disabled_range_is_not_scanned(self):
        from netbox_idrac_inventory.idrac.discovery import discover_range

        scan = DellScanRange.objects.create(
            name="off", targets="10.50.0.5", site=self.site, role=self.role,
            enabled=False,
        )
        with patch(
            "netbox_idrac_inventory.idrac.discovery.IdracClient"
        ) as mock_client:
            result = discover_range(scan)

        mock_client.assert_not_called()
        scan.refresh_from_db()
        self.assertIn("disabled", scan.message)
        self.assertIn("disabled", result["message"])

    def test_allowed_networks_filters_targets(self):
        from netbox_idrac_inventory.idrac.discovery import discover_range

        config = {
            "idrac_default_username": "root",
            "idrac_default_password": "pw",
            "idrac_verify_ssl": False,
            "idrac_timeout": 30,
            "manage_idrac_interface": False,
            "allowed_networks": ["10.50.0.0/24"],
        }
        scan = self._range(targets="10.50.0.5, 192.168.9.9")
        with patch(
            "netbox_idrac_inventory.idrac.discovery.get_plugin_config",
            side_effect=lambda plugin, key: config[key],
        ), patch(
            "netbox_idrac_inventory.idrac.discovery.IdracClient",
            return_value=self._fake_client("ALLOWTAG"),
        ), patch("netbox_idrac_inventory.idrac.discovery.sync_server"):
            result = discover_range(scan)

        self.assertEqual(result["created"], 1)
        self.assertEqual(result["disallowed"], 1)
        self.assertFalse(
            DellServer.objects.filter(idrac_address="192.168.9.9").exists()
        )
