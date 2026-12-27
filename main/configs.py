import base64
import datetime
import json
import os
import pprint
from urllib.parse import urlparse

from django.conf import settings
from django.core.checks import CheckMessage, Error, Info, Warning


def decode_json(encoded_str: str):
    """Decodes a Base64 string back to a JSON object."""
    decoded_data = base64.urlsafe_b64decode(encoded_str.encode()).decode()
    return json.loads(decoded_data)


# TODO: Add test cases for each parse_*
# TODO: Add proper explanation for the type ignores (How django handles the checks)
class EtlConfig:
    """
    To manage the parsing and validation of ETL configuration

    This class provides methods to:
    - Parse non-empty values from Django settings.
    - Parse and validate base URLs
    - Track checks (warnings and information) related to ETL configurations.
    """

    def parse_non_empty_value(self, settings_key: str) -> str:
        value = getattr(settings, settings_key)
        if value in [None, ""]:
            self.checks.append(
                Warning(
                    f"{settings_key}: Empty value",
                )
            )
        return value

    def parse_int_value_required(self, settings_key: str) -> int:  # type: ignore[reportReturnType]
        value = getattr(settings, settings_key)
        if value in [None, ""]:
            self.checks.append(
                Error(
                    f"{settings_key}: Empty value",
                )
            )
            return None  # type: ignore[reportReturnType]
        try:
            return int(value)
        except Exception:
            self.checks.append(
                Warning(
                    f"{settings_key}: Invalid value. {value}",
                )
            )

    def parse_date_value_required(self, settings_key: str) -> datetime.date:  # type: ignore[reportReturnType]
        value = getattr(settings, settings_key)
        if value in [None, ""]:
            self.checks.append(Error(f"{settings_key}: Empty value"))
            return None  # type: ignore[reportReturnType]
        try:
            return datetime.datetime.strptime(value, "%Y-%m-%d").date()
        except Exception:
            self.checks.append(Error(f"{settings_key}: Invalid value. {value}"))

    def parse_json_value(self, settings_key: str) -> dict | None:
        value = getattr(settings, settings_key)
        if value in [None, ""]:
            self.checks.append(Warning(f"{settings_key}: Empty value"))
            return
        try:
            return decode_json(value)
        except Exception as e:
            self.checks.append(Warning(f"{settings_key}: {e}"))

    def parse_base_url(
        self,
        settings_key: str,
        preserve_path: bool = False,
        strip_path_trailing_slash: bool = False,
    ) -> str | None:
        """
        Parse and validate a base URL.
        If the URL is invalid, it appends a warning.
        If the URL is changed, it appends a info.
        """
        url = getattr(settings, settings_key)
        parsed = urlparse(url or "")
        errors = []
        if url in ["", None]:
            errors.append("Not defined")
        else:
            if parsed.scheme == "":
                errors.append("Missing scheme")
            if parsed.netloc == "":
                errors.append("Missing netlock")
        if errors:
            self.checks.append(
                Warning(
                    f"{settings_key}: " + ", ".join(errors),
                    hint=f"{url} -> {parsed}",
                )
            )
            return None
        new_url = f"{parsed.scheme}://{parsed.netloc}"
        if preserve_path:
            parsed_path = parsed.path
            if strip_path_trailing_slash:
                parsed_path = parsed_path.rstrip("/")
            new_url = f"{new_url}{parsed_path}"
        if new_url != url:
            self.checks.append(
                Info(
                    f"{settings_key}: Value changed",
                    hint=f"{url} -> {new_url}",
                    id=settings_key,
                )
            )
        return new_url

    def parse_base_url_required(self, settings_key: str) -> str:
        """
        Parse and validate a base URL.
        If the URL is invalid, it appends a warning.
        If the URL is changed, it appends a info.
        """
        url = getattr(settings, settings_key)
        parsed = urlparse(url or "")
        errors = []
        if url in ["", None]:
            errors.append("Not defined")
        else:
            if parsed.scheme == "":
                errors.append("Missing scheme")
            if parsed.netloc == "":
                errors.append("Missing netlock")
        if errors:
            self.checks.append(
                Error(
                    f"{settings_key}: " + ", ".join(errors),
                    hint=f"{url} -> {parsed}",
                )
            )
            return None  # type: ignore[reportReturnType]
        new_url = f"{parsed.scheme}://{parsed.netloc}"
        if new_url != url:
            self.checks.append(
                Info(
                    f"{settings_key}: Value changed",
                    hint=f"{url} -> {new_url}",
                    id=settings_key,
                )
            )
        return new_url

    def parse_proxy_url(self) -> str | None:
        proxy_to_use = settings.REQUESTS_PROXY_TO_USE
        if not proxy_to_use:
            return None

        proxy_value = os.environ.get(proxy_to_use)

        if not proxy_value:
            # TODO(thenav56): Add additional validation with proxy format
            # TODO(thenav56): Test if it works with warning? May impact app startup
            self.checks.append(
                Error(
                    f"REQUESTS_PROXY_TO_USE is defined with reference `{proxy_to_use}`"
                    " but not provided in the environment variable"
                )
            )
        return proxy_value

    def __init__(self):
        # NOTE: Used by main/checks.py
        self.checks: list[CheckMessage] = []

        self.EOAPI_STAC_API_INTERNAL = self.parse_base_url(
            "EOAPI_STAC_API_INTERNAL", preserve_path=True, strip_path_trailing_slash=True
        )
        self.EOAPI_SYNC_LIMIT = self.parse_int_value_required("EOAPI_SYNC_LIMIT")
        self.EOAPI_STAC_API_PUBLIC = self.parse_base_url(
            "EOAPI_STAC_API_PUBLIC", preserve_path=True, strip_path_trailing_slash=True
        )
        self.GEOCODER_URL = self.parse_base_url_required("GEOCODER_URL")
        self.REQUESTS_PROXY_HOST = self.parse_proxy_url()

        self.DESINVENTAR_DATA_URL = self.parse_base_url_required("DESINVENTAR_DATA_URL")

        self.USGS_DATA_URL = self.parse_base_url_required("USGS_DATA_URL")
        self.USGS_START_DATE = self.parse_date_value_required("USGS_START_DATE")

        self.IBTRACS_DATA_URL = self.parse_base_url_required("IBTRACS_DATA_URL")

        # EMDAT
        self.EMDAT_URL = self.parse_base_url_required("EMDAT_URL")
        self.EMDAT_START_YEAR = self.parse_int_value_required("EMDAT_START_YEAR")
        self.EMDAT_END_YEAR = self.parse_int_value_required("EMDAT_END_YEAR")
        self.EMDAT_AUTHORIZATION_KEY = self.parse_non_empty_value("EMDAT_AUTHORIZATION_KEY")

        # CEMS
        self.CEMS_URL = self.parse_base_url_required("CEMS_URL")

        # GDACS
        self.GDACS_URL = self.parse_base_url_required("GDACS_URL")
        self.GDACS_START_DATE = self.parse_date_value_required("GDACS_START_DATE")

        # GFD
        self.GFD_CREDENTIAL = self.parse_json_value("GFD_CREDENTIAL")
        self.GFD_SERVICE_ACCOUNT = self.parse_non_empty_value("GFD_SERVICE_ACCOUNT")

        # GLIDE
        self.GLIDE_URL = self.parse_base_url_required("GLIDE_URL")
        self.GLIDE_START_DATE = self.parse_date_value_required("GLIDE_START_DATE")

        # IDMC
        self.IDMC_DATA_URL = self.parse_base_url_required("IDMC_DATA_URL")
        self.IDMC_CLIENT_ID = self.parse_non_empty_value("IDMC_CLIENT_ID")

        # IFRC
        self.IFRC_DATA_URL = self.parse_base_url_required("IFRC_DATA_URL")
        self.IFRC_EVENT_START_DATE = self.parse_date_value_required("IFRC_EVENT_START_DATE")

        # Charter
        self.CHARTER_S3_ENDPOINT_URL = self.parse_non_empty_value("CHARTER_S3_ENDPOINT_URL")
        self.CHARTER_S3_ACCESS_KEY_ID = self.parse_non_empty_value("CHARTER_S3_ACCESS_KEY_ID")
        self.CHARTER_S3_SECRET_ACCESS_KEY = self.parse_non_empty_value("CHARTER_S3_SECRET_ACCESS_KEY")
        self.CHARTER_S3_BUCKET_NAME = self.parse_non_empty_value("CHARTER_S3_BUCKET_NAME")

        # PDC
        # -- ARC GIS
        self.PDC_ARCGIS_DOMAIN = self.parse_base_url_required("PDC_ARCGIS_DOMAIN")
        # -- Credentials
        self.PDC_ARCGIS_PASSWORD = self.parse_non_empty_value("PDC_ARCGIS_PASSWORD")
        self.PDC_ARCGIS_USERNAME = self.parse_non_empty_value("PDC_ARCGIS_USERNAME")
        # -- Sentry
        self.PDC_SENTRY_BASE_URL = self.parse_base_url_required("PDC_SENTRY_BASE_URL")
        self.PDC_SENTRY_AUTHORIZATION_KEY = self.parse_non_empty_value("PDC_SENTRY_AUTHORIZATION_KEY")
        self.PDC_START_DATE = self.parse_date_value_required("PDC_START_DATE")
        # -- Historical sweeper
        self.PDC_SWEEP_LIMIT = self.parse_int_value_required("PDC_SWEEP_LIMIT")
        self.PDC_SWEEP_LOOKBACK_DAYS = self.parse_int_value_required("PDC_SWEEP_LOOKBACK_DAYS")

    def get_http_proxy(self) -> dict[str, str] | None:
        if self.REQUESTS_PROXY_HOST:
            return {
                "http": self.REQUESTS_PROXY_HOST,
                "https": self.REQUESTS_PROXY_HOST,
            }
        return None

    def debug_print(self):
        pprint.pp(self.__dict__, indent=2)


etl_config = EtlConfig()
# etl_config.debug_print()
