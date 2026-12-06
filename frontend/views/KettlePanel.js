(function (global) {
  const { defineComponent, ref, onMounted } = Vue;

  global.KettlePanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">分散釜与投料</h2>
        <p class="lot-meta">未对中禁止记湿重；双路投料须分通道登记；溶剂阀断禁开研磨计时；清洗没完，下一色相不许开。</p>
        <div class="panel-grid">
          <div class="panel-card" v-for="k in kettles" :key="k.kettle_no">
            <h3>{{ k.label }}（{{ k.kettle_no }}）</h3>
            <div class="tag-row">
              <span class="tag" :class="k.aligned ? 'ok' : 'warn'">对中 {{ k.aligned ? '是' : '否' }}</span>
              <span class="tag" :class="k.solvent_valve_ok ? 'ok' : 'warn'">溶剂阀</span>
              <span class="tag" :class="k.wash_complete ? 'ok' : 'warn'">清洗 {{ k.wash_complete ? '已戳齐' : '未完成' }}</span>
            </div>
            <p class="lot-meta">釜壁当前色相（残留）：<strong>{{ k.current_hue || '空载' }}</strong></p>
            <p class="lot-meta">占用批次 {{ k.occupied_lot_id || '空闲' }}</p>
            <div class="field">
              <label>批次 ID</label>
              <input v-model.number="feed.lot_id" type="number" />
            </div>
            <div class="field">
              <label>通道</label>
              <select v-model="feed.channel">
                <option value="A">A 路</option>
                <option value="B">B 路</option>
              </select>
            </div>
            <div class="field">
              <label>湿重 g</label>
              <input v-model.number="feed.wet_weight_g" type="number" step="0.1" />
            </div>
            <div class="field">
              <label>溶剂减重 g</label>
              <input v-model.number="feed.solvent_reduction_g" type="number" step="0.1" />
            </div>
            <button class="btn primary" @click="submitFeed(k.kettle_no)">登记投料</button>
            <button class="btn" style="margin-left:6px" @click="completeWash(k.kettle_no)">标记清洗完成</button>

            <div class="drawer-section" style="margin-top:0.75rem">
              <h3>下一色相开磨</h3>
              <div class="field">
                <label>下一色相</label>
                <input v-model="nextHueMap[k.kettle_no]" type="text" placeholder="如 品红" />
              </div>
              <p class="lot-meta" v-if="!k.grind_enabled">釜壁还挂着 {{ k.current_hue || '上一色' }} 痕，开磨按钮保持灰。</p>
              <button
                class="btn primary"
                :disabled="!k.grind_enabled"
                :title="k.grind_enabled ? '' : '清洗未完成，禁止开下一色相'"
                @click="startGrind(k.kettle_no)"
              >开磨</button>
              <button class="btn" :disabled="k.grind_enabled" @click="registerIntent(k.kettle_no)">登记影子意向</button>
            </div>

            <div class="drawer-section" style="margin-top:0.75rem">
              <h3>清洗闸边栏 · 影子下一色相意向</h3>
              <table class="table-mini" v-if="intents[k.kettle_no] && intents[k.kettle_no].length">
                <tr v-for="i in intents[k.kettle_no]" :key="i.id">
                  <td>{{ i.next_hue }}</td>
                  <td>{{ i.promoted ? '已升正 ' + i.promoted_at : '影子（不改当前色相）' }}</td>
                </tr>
              </table>
              <p class="empty-hint" v-else>暂无影子意向</p>
            </div>
          </div>
        </div>
        <p v-if="message" class="error-banner" style="margin-top:1rem">{{ message }}</p>
      </div>
    `,
    setup() {
      const kettles = ref([]);
      const message = ref("");
      const intents = ref({});
      const nextHueMap = ref({ 3: "品红" });
      const feed = ref({
        lot_id: 1,
        channel: "A",
        wet_weight_g: 120,
        solvent_reduction_g: 8,
        same_pen_aligned: true,
      });

      async function load() {
        const data = await InkApi.kettles();
        kettles.value = data.kettles || [];
        const collected = {};
        await Promise.all(
          (data.kettles || []).map(async (k) => {
            const side = await InkApi.washIntents(k.kettle_no);
            collected[k.kettle_no] = side.intents || [];
          })
        );
        intents.value = collected;
      }

      async function submitFeed(kettleNo) {
        message.value = "";
        try {
          await InkApi.feed(kettleNo, feed.value);
          message.value = "釜 " + kettleNo + " 投料已登记";
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function completeWash(kettleNo) {
        try {
          await InkApi.washComplete(kettleNo);
          message.value = "釜 " + kettleNo + " 清洗完成戳已落（带完成时刻）";
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function registerIntent(kettleNo) {
        message.value = "";
        try {
          const hue = nextHueMap.value[kettleNo];
          await InkApi.washIntent(kettleNo, hue);
          message.value = "影子意向已登记在清洗闸边栏，当前色相不变";
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function startGrind(kettleNo) {
        message.value = "";
        try {
          const hue = nextHueMap.value[kettleNo];
          const r = await InkApi.grindStart(kettleNo, hue);
          message.value = "釜 " + kettleNo + " 已开磨 " + r.next_hue + "，操作人 " + r.actor;
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      onMounted(load);
      return {
        kettles,
        feed,
        intents,
        nextHueMap,
        submitFeed,
        completeWash,
        registerIntent,
        startGrind,
        message,
      };
    },
  });
})(window);
