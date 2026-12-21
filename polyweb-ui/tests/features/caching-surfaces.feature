@caching @stub @smoke
Feature: Caching management surfaces
  Project admins inspect cache analytics and entries on the Project Usage dashboard, edit
  project cache scope and TTL in Project Settings, set the system retrieval
  policy in System > Storage and shared models in System > Models, while the
  retired System > Cache path redirects to Storage and non-admin members are
  redirected cleanly.

  Scenario: Admin inspects cache analytics on the unified Usage dashboard and confirms single-entry delete
    Given the projects backend is stubbed for a system administrator
    And I am a member of project Alpha with role project_admin
    When I open the "usage" section of project Alpha
    And I choose the "7d" usage window
    Then the page URL query should include "window=7d"
    And the cache analytics summary shows "75.0% hit rate", "$0.06", and "15.0x faster"
    And the cached entries table lists "python asyncio guide"
    When I confirm deleting the cached entry "python asyncio guide (Tavily, Search)"
    Then I see "Entry deleted"
    And the cached entries table no longer lists "python asyncio guide"

  Scenario: Admin updates Project Settings Caching tab via SettingsSaveBar
    Given the projects backend is stubbed for a system administrator
    And the provider configuration is stubbed
    And I am a member of project Alpha with role project_admin
    When I open the Settings page of project Alpha
    And I select the "Caching" view tab
    Then the page URL query should include "tab=caching"
    And I see the heading "Cache policy"
    When I choose cache setting "Cache scope" option "Project only"
    And I set cache setting "Cache lifetime (seconds)" to "900"
    Then a single SettingsSaveBar shows "2 unsaved changes"
    When I save via the SettingsSaveBar
    Then I see "Settings saved"
    And project Alpha cache settings show "Project only" and "900"

  Scenario: Admin follows the retired System Cache path to Storage and saves the retrieval policy
    Given the projects backend is stubbed for a system administrator
    When I open the workspace page "/system/cache"
    Then I see the heading "Storage"
    And the page explains that cache settings moved to Storage and Models
    And the retrieval prerequisites show "SQLite ready" and a disabled embedding model linked to Models
    When I choose cache setting "Retrieval strategy" option "Keyword (BM25)"
    And I save the cache policy
    Then I see "Cache policy saved"
    When a non-admin member visits "/system/storage"
    Then the member is redirected away from "/system/storage" without system cache controls
