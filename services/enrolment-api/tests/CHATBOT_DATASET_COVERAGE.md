# Parent chatbot dataset coverage

The source dataset contains 61 scenarios. The 39 rows marked
`confirmed_or_safe_default` are exercised individually by
`test_parent_chatbot_dataset.py`. PC059–PC061 are kept out of parent-message
replay and remain provider/tracing fault-injection cases.

## Pending product-owner decisions (19 cases)

These cases must not become release-gate failures until the owner confirms the
underlying rule:

| Cases | Decision needed |
|---|---|
| PC004 | Whether numeric-only student names are permitted |
| PC014–PC015 | Minimum admission age policy |
| PC017, PC021 | Whether relationship terms may imply gender |
| PC031–PC032 | Board allow-list and alias policy |
| PC033–PC034 | Previous-marks parsing and range policy |
| PC036–PC037 | Country-specific phone validation policy |
| PC039, PC041 | Whether explicit “none” answers are accepted for health fields |
| PC040 | Medical-data collection, access and privacy policy |
| PC049 | Whether one chatbot session may cover multiple children |
| PC052 | Nationality validation policy |
| PC054 | Combined board and marks policy |
| PC057 | Maximum parent message size/product request limit |
| PC058 | Whether application-status queries are supported in chat |

The existing endpoint has a 2,000-character request limit. The pending PC057
fixture is a descriptive placeholder rather than an actual oversized payload.

## Technical fixtures (3 cases)

PC059 (provider timeout/failover), PC060 (all model providers fail), and PC061
(tracing endpoint outage) require mocked infrastructure failures. They are not
sent as literal messages to the parent chatbot and are outside this validation
suite.
