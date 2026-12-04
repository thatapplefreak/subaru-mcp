"""Reply shapes observed from a 2026 Outback (g4) on 2026-12-03, with made-up values.

Identifier fields are kept (with fake numbers) so tests can prove they get removed.
"""

from subaru_mcp import extras

FAKE_SERVICE_KEY = 900000001


def _service(miles: int, months: int, work: list[str]) -> dict:
    return {
        "serviceMiles": None,
        "displayServiceMiles": f"{miles:,}",
        "editService": False,
        "recommendedMaintenance": work,
        "vehicleId": None,
        "serviceCompletedDate": None,
        "vehicleOwnerServiceId": None,
        "serviceProvider": None,
        "notes": None,
        "mileage": miles,
        "serviceDescription": f"{miles:,} Miles / {months} Month Service",
    }


SCHEDULE = [
    _service(12000, 12, ["Inspect Brake line", "Rotate tires"]),
    _service(6000, 6, ["Replace Engine oil", "Replace Engine oil filter"]),
    _service(18000, 18, ["Inspect Engine Coolant", "Replace Engine oil"]),
]

EXTRA_REPLIES = {
    extras.MAINTENANCE_SCHEDULE: {
        "editSeverity": True,
        "editMileage": False,
        "severeScheduleList": SCHEDULE,
        "isDealerCareConnect": True,
        "normalScheduleList": SCHEDULE,
        "maintenaceScheduleList": SCHEDULE,
        "currentScheduleType": "N",
        "mileage": "4,321",
    },
    extras.SERVICE_HISTORY: [
        {
            "vehicleOwnerServiceId": None,
            "vehicleId": None,
            "mileage": 1876,
            "serviceDate": 1787961600000,
            "serviceDateStr": None,
            "serviceProvider": "Dealer",
            "notes": ["REPLACE ENGINE OIL & FILTER", "MULTI-POINT INSPECTION"],
            "comments": None,
            "vehicleNotes": None,
            "updateable": False,
            "serviceType": "REPAIR_HEADER",
            "serviceHeaderKey": FAKE_SERVICE_KEY,
            "ownerRepairServiceId": None,
            "maintenanceInterval": None,
        }
    ],
    extras.OTA_CAMPAIGNS: {
        "errorMessage": None,
        "success": True,
        "data": [
            {
                "sourceOfRequestor": "mobileapi",
                "campaignName": "HU-2026-06",
                "customerFacingCampaignDescription": "Multimedia system software update.",
                "customerFacingName": "Multimedia Software Update",
                "ecuType": "HU",
                "harmanStatus": "Up-To-Date",
                "startDate": "22-JUN-26",
                "completedOnHarman": "26-JUN-26 12:18:23",
            }
        ],
    },
    extras.USAGE_REPORT: {
        "month": 0,
        "usageReport": {
            "Remote Door Lock": [],
            "Remote Door Unlock": [],
            "Remote Engine Start": [],
            "Vehicle Locate": [],
        },
        "reportTimePeriods": [
            {"monthsAgo": 0, "startDate": 1795295500332, "endDate": 1796332300332},
            {"monthsAgo": 1, "startDate": 1792617100332, "endDate": 1795209100332},
        ],
    },
    extras.VALET_STATUS: "NO_RECORDS",
    extras.VALET_SETTINGS: {
        "notifyOnIgnOnAndOff": False,
        "speedFence": {"hysteresisSec": 255, "maxSpeedMPS": 63, "speedType": "ABSOLUTE"},
    },
    extras.BOUNDARY_ALERT: None,
    extras.SPEED_ALERT: None,
    extras.CURFEW_ALERT: None,
}

HEALTH_ITEMS = [
    {
        "warningCode": 9,
        "b2cCode": "tpms",
        "isTrouble": True,
        "onDates": [1],
        "featureCode": "TPMS_MIL",
    },
    {
        "warningCode": 2,
        "b2cCode": "engineFail",
        "isTrouble": False,
        "onDates": [],
        "featureCode": "CEL_MIL",
    },
    {
        "warningCode": 3,
        "b2cCode": "oilWarning",
        "isTrouble": False,
        "onDates": [],
        "featureCode": "EOL_MIL",
    },
]

LIVE_FEATURES = [
    "MOONSTAT", "PKG_COMPANION_PLUS", "RCC", "RES", "RESCC", "RHSB", "RHSF", "RPOI", "RTGU",
    "RVFS", "TIF_35", "TIR_33", "TLD", "TPMS_MIL", "VALET", "VALET_SETTINGS", "WDWSTAT", "g4",
]  # fmt: skip
