<template>
  <v-container id="main-container">
    <router-view name="content" :key="contentKey" />
  </v-container>

  <cz-notifications/>

  <link
    href="https://fonts.googleapis.com/css?family=Roboto:100,300,400,500,700,900"
    rel="stylesheet"
  />
  <link
    href="https://cdn.jsdelivr.net/npm/@mdi/font@6.x/css/materialdesignicons.min.css"
    rel="stylesheet"
  />
</template>

<script lang="ts">
import { Component, Vue, toNative } from "vue-facing-decorator";
import { CzNotifications } from "@cznethub/cznet-vue-core";

@Component({
  name: "app",
  components: { CzNotifications },
})
class App extends Vue {
  get contentKey() {
    if (this.$route.name !== "search") {
      return this.$route.fullPath;
    }

    const query = { ...this.$route.query };
    delete query.gr;
    if (!query.sortBy || (query.sortBy === "relevance" && (!query.order || query.order === "asc"))) {
      delete query.sortBy;
      delete query.order;
    }
    const entries = Object.entries(query)
      .map(([key, value]) => [key, Array.isArray(value) && value.length === 1 ? value[0] : value] as const)
      .sort(([a], [b]) => a.localeCompare(b));
    return JSON.stringify([this.$route.path, entries]);
  }

  created() {}
}
export default toNative(App);
</script>

<style lang="scss" scoped></style>