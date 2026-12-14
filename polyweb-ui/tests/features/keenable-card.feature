@keenable-cr1 @stub
Feature: Keenable balances and rate windows
  The Keenable row shows its request balance as counts, with no bar.
  Rate windows show a label and a toned percent; tones show remaining
  capacity. Counts show whole numbers. Keyless costs show Free.

  Background:
    Given I navigate to the web application

  @keenable-cr1 @stub @funds
  Scenario Outline: K09 Keenable keyed balance counts at <remaining> capacity
    Given the Keenable card fixture uses "keyed" access with "<remaining>" capacity
    When I navigate directly to "/system/quotas"
    Then the Keenable balance shows "<shown> / 100,000 requests" with no bar

    Examples:
      | remaining | shown   |
      | 100000    | 100,000 |
      | 75000     | 75,000  |
      | 50000     | 50,000  |
      | 25000     | 25,000  |
      | 0         | 0       |

  @keenable-cr1 @stub @rate
  Scenario Outline: K09 Keenable keyless rate tone at <remaining> capacity
    Given the Keenable card fixture uses "keyless" access with "<remaining>" capacity
    When I navigate directly to "/system/quotas"
    Then the Keenable "search" window shows "<percent>" percent in the "<tone>" tone

    Examples:
      | remaining      | percent | tone    |
      | 1000.00000000  | 100     | healthy |
      | 750.00000000   | 75      | warning |
      | 500.00000000   | 50      | warning |
      | 250.00000000   | 25      | warning |
      | 0              | 0       | danger  |

  @keenable-cr1 @stub @rows
  Scenario: K09 Keenable search and fetch rate rows show separate hourly pools
    Given the Keenable card fixture uses "keyless" access with "1000.00000000" capacity
    When I navigate directly to "/system/quotas"
    And I open the Keenable quota details
    Then the Keenable details should show "1,000 of 1,000 requests left this hour"
    And the Keenable details should show "Search rate limit"
    And the Keenable details should show "Fetch rate limit"
    When I cancel the Keenable details
    Then the Keenable rate windows each keep their label and percent on one line

  @keenable-cr1 @stub @counts
  Scenario: K10 Keenable request counts show whole numbers with Free costs and no bar
    Given the Keenable card fixture uses "keyless" access with "1000.00000000" capacity
    When I navigate directly to "/system/quotas"
    And I open the Keenable quota details
    Then the Keenable request counts contain no decimal part
    And the Keenable keyless costs show Free
    And the Keenable row should show no funds bar

  @keenable-cr1 @stub @confidence
  Scenario: K11 Keenable keyless details omit authoritative confidence with costs intact
    Given the Keenable card fixture uses "keyless" access with "1000.00000000" capacity
    When I navigate directly to "/system/quotas"
    And I open the Keenable quota details
    Then the Keenable keyless details contain no authoritative label
    And the Keenable details should show "1,000 of 1,000 requests left this hour"
    And the Keenable details should show "Search rate limit"

  @keenable-cr1 @stub @actions
  Scenario: K09 Keenable actions and details control stay reachable with Escape return
    Given the Keenable card fixture uses "keyed" access with "100000" capacity
    When I navigate directly to "/system/quotas"
    Then the Keenable row should offer no Refresh action
    And the Keenable row should offer no Set budget action
    And the Keenable row should show the "View balance history" action
    When I open the Keenable quota details
    Then the Keenable details should show "Search cost"
    And the Keenable details should show "Fetch cost"
    When I cancel the Keenable details
    Then the Keenable details control regains focus
