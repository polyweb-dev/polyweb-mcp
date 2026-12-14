@stub @oauth
Feature: Parallel OAuth connects a vault key's balance
  Scenario: An owner adds a Parallel API key and connects its balance in one dialog
    Given the projects backend is stubbed for a system administrator
    When I open Keys and pools
    And I add a Parallel API key labelled "Alpha Parallel" with its balance connection
    Then the vault OAuth dialog shows the verification code and link
    When Parallel approves vault key "Alpha Parallel balance"
    Then the vault key "Alpha Parallel balance" shows its balance connected
