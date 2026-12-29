package io.xclaw.mobile

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NetworkPolicyTest {
    @Test
    fun parsesLegacyAndExplicitSharedPolicies() {
        val legacy = NetworkPolicy.parse(
            """{"pool":null,"using_legacy_defaults":true,"options":[{"id":"direct","available":true},{"id":"ldy","available":true},{"id":"claw","available":false}],"available":true,"disabled_reason":null}""",
        )
        assertNull(legacy.pool)
        assertTrue(legacy.usingLegacyDefaults)
        assertEquals(listOf("direct", "ldy", "claw"), legacy.options.map { it.id })
        assertFalse(legacy.options.last().available)
        assertEquals("默认", legacy.shortLabelFor(legacy.pool))
        assertEquals("不使用代理（直连）", legacy.labelFor("direct"))
        assertEquals("灵动云代理池", legacy.labelFor("ldy"))
        assertEquals("独角兽代理池", legacy.labelFor("claw"))
        assertEquals("直连", legacy.shortLabelFor("direct"))
        assertEquals("灵动云", legacy.shortLabelFor("ldy"))
        assertEquals("独角兽", legacy.shortLabelFor("claw"))
        assertFalse(legacy.llmUsesDedicatedProxy)
        assertNull(legacy.runtime)
        assertNull(legacy.summary)
        assertEquals("", legacy.disabledReason)

        val selected = NetworkPolicy.parse(
            """{"pool":"claw","using_legacy_defaults":false,"options":[],"available":true,"disabled_reason":null}""",
        )
        assertEquals("claw", selected.pool)
        assertFalse(selected.usingLegacyDefaults)
    }

    @Test
    fun parsesRuntimeControlResponseAndFriendlyLabels() {
        val policy = NetworkPolicy.parse(
            """
            {
              "ok": true, "summary": "代理节点已重载", "available": true,
              "pool": "ldy", "using_legacy_defaults": false,
              "options": [{"id":"ldy","available":true}, {"id":"claw","available":false}],
              "pool_labels": {"ldy":"  测试代理池  ", "direct":null, "claw":""},
              "llm_uses_dedicated_proxy": true,
              "runtime": {
                "enabled":true, "managed":true, "state":"degraded", "uptime_seconds":123.4,
                "restart_count":2, "last_reload_at":"2026-12-29T07:10:00Z", "last_error":"测试错误",
                "pools":{
                  "ldy":{"label":"测试代理池","configured":true,"node_count":14,"urltest_count":7,
                         "listening":true,"source_format":"sing-box","source_updated_at":"2026-12-29T07:00:00Z"},
                  "claw":{"label":"独角兽代理池","configured":true,"node_count":34,"urltest_count":24,
                          "listening":false,"source_format":"clash","source_updated_at":null}
                }
              }
            }
            """.trimIndent(),
        )
        assertEquals("ldy", policy.pool)
        assertEquals("代理节点已重载", policy.summary)
        assertEquals("测试代理池", policy.routeLabel())
        assertEquals("测试", policy.shortLabelFor("ldy"))
        assertEquals("不使用代理（直连）", policy.labelFor("direct"))
        assertEquals("独角兽代理池", policy.labelFor("claw"))
        assertTrue(policy.llmUsesDedicatedProxy)

        val runtime = requireNotNull(policy.runtime)
        assertTrue(runtime.enabled)
        assertTrue(runtime.managed)
        assertEquals("degraded", runtime.state)
        assertEquals(123.4, runtime.uptimeSeconds, 0.0)
        assertEquals(2, runtime.restartCount)
        assertEquals("2026-12-29T07:10:00Z", runtime.lastReloadAt)
        assertEquals("测试错误", runtime.lastError)
        assertEquals(
            ProxyRuntimePool("测试代理池", true, 14, 7, true, "sing-box", "2026-12-29T07:00:00Z"),
            runtime.pools["ldy"],
        )
        assertEquals(ProxyRuntimePool("独角兽代理池", true, 34, 24, false, "clash", null), runtime.pools["claw"])
        assertTrue(runtime.canStop())
        assertEquals(
            "内置代理模块：降级\n测试 14 节点 · 就绪 / 独角兽 34 节点 · 端口未就绪",
            policy.runtimeSummary(detailed = false),
        )
        val detailed = requireNotNull(policy.runtimeSummary(detailed = true))
        assertTrue(detailed.contains("测试 14 节点 · 就绪 / 独角兽 34 节点 · 端口未就绪"))
        assertTrue(detailed.contains("运行 2 分钟 3 秒 · 重启 2 次"))
        assertTrue(detailed.contains("测试错误"))
    }

    @Test
    fun safelyParsesAbsentAndPartialOptionalObjects() {
        val absent = NetworkPolicy.parse(
            """{"pool":null,"using_legacy_defaults":true,"options":[],"available":false,"disabled_reason":"未开放","runtime":null,"pool_labels":null,"llm_uses_dedicated_proxy":null}""",
        )
        assertFalse(absent.available)
        assertEquals("未开放", absent.disabledReason)
        assertEquals("继承启动配置", absent.routeLabel())
        assertFalse(absent.llmUsesDedicatedProxy)
        assertNull(absent.runtime)
        assertNull(absent.runtimeSummary(detailed = true))

        val partial = NetworkPolicy.parse(
            """{"pool":"direct","using_legacy_defaults":false,"options":[],"available":true,"runtime":{"state":"stopped","uptime_seconds":-1,"pools":{"ldy":{},"claw":null}}}""",
        )
        val runtime = requireNotNull(partial.runtime)
        assertFalse(runtime.enabled)
        assertFalse(runtime.managed)
        assertFalse(runtime.canStop())
        assertEquals("已停止", runtime.stateLabel())
        assertEquals(0.0, runtime.uptimeSeconds, 0.0)
        assertEquals(0, runtime.restartCount)
        assertNull(runtime.lastError)
        assertNull(runtime.lastReloadAt)
        assertEquals(mapOf("ldy" to ProxyRuntimePool(null, false, 0, 0, false, null, null)), runtime.pools)
        assertNull(partial.runtimeSummary(detailed = false))
    }

    @Test
    fun policyTargetRequiresTheActiveRunningDashboard() {
        val bridge = BridgeUiState(
            state = "running", proxyOrigin = "http://127.0.0.1:8080", dashboardRevision = 3, profileId = "active",
        )
        assertEquals(NetworkPolicyTarget("active", "http://127.0.0.1:8080", 3), bridge.networkPolicyTarget("active"))
        assertNull(bridge.networkPolicyTarget("other"))
        assertNull(bridge.copy(state = "connecting").networkPolicyTarget("active"))
        assertNull(bridge.copy(proxyOrigin = "").networkPolicyTarget("active"))
    }

    @Test(expected = IllegalArgumentException::class)
    fun rejectsUnknownPool() {
        NetworkPolicy.parse(
            """{"pool":"other","using_legacy_defaults":false,"options":[],"available":true}""",
        )
    }
}
