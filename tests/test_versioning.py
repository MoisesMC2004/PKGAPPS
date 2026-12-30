from __future__ import annotations

import unittest
from datetime import date

from pkgapps.errors import DependencyError, PkgappsError, ValidationError
from pkgapps.versioning import (
    compare_versions,
    extract_version_from_text,
    next_monotonic_fallback_version,
    normalize_pkgver,
)


class VersioningTests(unittest.TestCase):
    def test_extracts_jetbrains_four_part_version_and_compares_with_vercmp(self) -> None:
        url = "https://download.jetbrains.com/toolbox/jetbrains-toolbox-3.10.1.90348.tar.gz"
        version = extract_version_from_text(url)
        self.assertEqual(version, "3.10.1.90348")
        self.assertEqual(compare_versions("3.10.1.90348", "3.10.1.91000"), -1)
        self.assertEqual(compare_versions("3.10.1.91000", "3.10.1.90348"), 1)
        self.assertEqual(compare_versions("3.10.1.90348", "3.10.1.90348"), 0)

    def test_extracts_version_from_antigravity_path_without_build_number(self) -> None:
        url = (
            "https://storage.googleapis.com/antigravity-public/antigravity-hub/"
            "2.43.0-5263520628080640/linux-x64/Antigravity.tar.gz"
        )
        self.assertEqual(extract_version_from_text(url), "2.43.0")

    def test_extract_prefers_basename_and_strips_query_and_fragment(self) -> None:
        url = "https://cdn.example.com/1.0.0/app-2.3.4.5.tar.xz?token=9.9.9#section-8.8.8"
        self.assertEqual(extract_version_from_text(url), "2.3.4.5")

        query_only = "https://cdn.example.com/releases/download?version=4.5.6#7.8.9"
        self.assertIsNone(extract_version_from_text(query_only))

    def test_extract_handles_two_to_five_part_versions_and_dates(self) -> None:
        cases = (
            ("release-1.2.zip", "1.2"),
            ("app-2026.12.23.AppImage", "2026.12.23"),
            ("tool-1.2.3.4.5.tar.gz", "1.2.3.4.5"),
            ("v1.0.0-rc2", "1.0.0rc2"),
            ("app-1.2.3-beta.1-linux-x86_64.tar.gz", "1.2.3beta1"),
            ("app-1.2.3-ubuntu22.04.tar.gz", "1.2.3"),
            ("v2.1.0-pre.3", "2.1.0pre3"),
            ("https://example.com/app-v1.4.2.deb", "1.4.2"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_version_from_text(text), expected)

    def test_extract_ignores_host_arch_and_extensionless_noise(self) -> None:
        cases = (
            "",
            "   ",
            "https://v2.example.com/downloads/app-linux-x86_64",
            "https://v2.cdn.example.com/arm64/latest",
            "https://api.example.com/v2/releases/download",
            "my-app-x86_64.AppImage",
            "my-app-arm64.tar.gz",
            "app-v2-linux-x64",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertIsNone(extract_version_from_text(text))

    def test_prerelease_normalization_and_real_vercmp_ordering(self) -> None:
        self.assertEqual(normalize_pkgver("1.0-beta.1"), "1.0beta1")
        self.assertEqual(normalize_pkgver("1.0_rc2"), "1.0rc2")
        self.assertEqual(normalize_pkgver("1.0-alpha.1"), "1.0alpha1")
        self.assertEqual(normalize_pkgver("1.0_BETA.2"), "1.0beta2")
        self.assertEqual(normalize_pkgver("1.0-pre1"), "1.0pre1")
        self.assertEqual(normalize_pkgver("1.0-RC.3"), "1.0rc3")
        self.assertEqual(normalize_pkgver("1.0-a1"), "1.0a1")
        self.assertEqual(normalize_pkgver("1.0-b2"), "1.0b2")
        self.assertEqual(normalize_pkgver("v2.1.0-pre.3"), "2.1.0pre3")

        self.assertEqual(compare_versions("1.0beta1", "1.0"), -1)
        self.assertEqual(compare_versions("1.0rc2", "1.0"), -1)
        self.assertEqual(compare_versions("1.0alpha1", "1.0beta1"), -1)
        self.assertEqual(compare_versions("2.1.0pre3", "2.1.0"), -1)
        self.assertEqual(compare_versions("1.0a1", "1.0"), -1)
        self.assertEqual(compare_versions("1.0b2", "1.0"), -1)

    def test_normalize_pkgver_sanitizes_disallowed_chars_and_rejects_empty(self) -> None:
        self.assertEqual(normalize_pkgver("  V1.2.3-4  "), "1.2.3.4")
        self.assertEqual(normalize_pkgver("1.0:2/3-4 5"), "1.023.45")
        self.assertEqual(normalize_pkgver("..1..2.."), "1.2")
        self.assertEqual(normalize_pkgver("_1.0+git_"), "1.0+git")
        self.assertEqual(normalize_pkgver("vbeta"), "vbeta")

        normalized = normalize_pkgver("1.0:2/3 - 4\t5")
        for forbidden in ("-", ":", "/", " ", "\t"):
            self.assertNotIn(forbidden, normalized)

        for bad in ("", "   ", "---", "...___+++", ":///"):
            with self.subTest(raw=bad):
                with self.assertRaises(ValidationError) as ctx:
                    normalize_pkgver(bad)
                self.assertEqual(ctx.exception.code, "INVALID_PKGVER")

    def test_next_monotonic_fallback_version_increments_and_rolls_over(self) -> None:
        day1 = date(2026, 12, 23)
        day2 = date(2026, 12, 24)

        self.assertEqual(next_monotonic_fallback_version(None, today=day1), "0.0.20261223.1")
        self.assertEqual(next_monotonic_fallback_version("1.2.3", today=day1), "0.0.20261223.1")

        v1 = "0.0.20261223.1"
        v2 = next_monotonic_fallback_version(v1, today=day1)
        self.assertEqual(v2, "0.0.20261223.2")
        self.assertEqual(compare_versions(v1, v2), -1)

        v3 = next_monotonic_fallback_version(v2, today=day2)
        self.assertEqual(v3, "0.0.20261224.1")
        self.assertEqual(compare_versions(v2, v3), -1)

    def test_compare_versions_fails_explicitly_when_vercmp_missing_or_input_invalid(self) -> None:
        with self.assertRaises((DependencyError, PkgappsError, RuntimeError)):
            compare_versions("1.0", "2.0", vercmp_bin="pkgapps-nonexistent-vercmp-xyz")

        for bad_v1, bad_v2 in (("", "1.0"), ("1.0", "   "), ("-1.0", "1.0"), ("1.0\n2", "1.0"), ("1 0", "1.0")):
            with self.subTest(v1=bad_v1, v2=bad_v2):
                with self.assertRaises(ValidationError) as ctx:
                    compare_versions(bad_v1, bad_v2)
                self.assertEqual(ctx.exception.code, "INVALID_PKGVER")


if __name__ == "__main__":
    unittest.main()
